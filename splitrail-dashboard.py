#!/usr/bin/env python3
"""一鍵彙總 Claude Code / Codex CLI / Antigravity CLI 三家用量。

跑 `splitrail.exe stats`，把 JSON 結果聚合成一張總覽表印出來。
費用是用本機 token 紀錄乘上官方 API 單價的估算值（Claude 由 splitrail 計算，
Codex／Antigravity 自行計算），不是官方帳單金額，
只拿來看相對趨勢，對帳請以官方帳單為準。
"""
import json
import os
import re
import shutil
import ssl
import subprocess
import concurrent.futures
import tempfile
import threading
import sys
import datetime
import glob
import io
import sqlite3
import time
import urllib.error
import urllib.request
import webbrowser

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def find_splitrail_exe():
    """只用腳本同層目錄的 splitrail.exe（不退回用名稱在 PATH／目前資料夾尋找，避免誤執行同名的其他程式）。"""
    return os.path.join(SCRIPT_DIR, "splitrail.exe")


SPLITRAIL_EXE = find_splitrail_exe()

# 跟 openusage 風格對齊的配色，順序 = 圖例排序
COLORS = {
    "Claude Code": "#CF7650",
    "Codex CLI": "#2F9A7E",
    "Antigravity CLI": "#8577DC",
}
DEFAULT_COLOR = "#8A8F98"


def run_splitrail():
    try:
        result = subprocess.run(
            [SPLITRAIL_EXE, "stats"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        print("找不到 splitrail.exe，請依 README 安裝步驟下載並放進本資料夾", file=sys.stderr)
        sys.exit(1)
    if result.returncode != 0:
        print("splitrail.exe 執行失敗：", result.stderr.strip(), file=sys.stderr)
        sys.exit(1)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        print("無法解析 splitrail 輸出的 JSON：", result.stdout[:500], file=sys.stderr)
        sys.exit(1)


def window_label(seconds):
    if seconds == 18000:
        return "5 小時"
    if seconds == 604800:
        return "每週"
    return f"{seconds // 86400} 天" if seconds >= 86400 else f"{seconds // 3600} 小時"


# ---------- 訂閱額度：直接查官方用量 API（Claude token 過期時由本儀表板自己換新） ----------
CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code 的 OAuth client（同 OpenUsage）
CLAUDE_OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
# Claude Code 的 User-Agent：重置券只回給這個來源；token 端點前的 Cloudflare 會以 403 (error 1010)
# 擋掉 Python 預設的 User-Agent（2026-09-27 實測）
CLAUDE_CLI_UA = "claude-cli/2.1.283 (external, cli)"


def refresh_claude_token(cred_path):
    """token 過期（或 5 分鐘內到期）時用 refresh token 換新，並寫回 ~/.claude/.credentials.json。

    refresh token 用過即作廢，一定要寫回，否則 Claude Code CLI 下次拿舊的會被要求重新登入。
    **同一時間只能有一個程式負責換新**（不要同時開 Pane／OpenUsage 這類也會換 token 的工具）。防護：
    寫入前備份到 .credentials.json.splitrail-bak、沿用原本的 scopes、只改 token 相關欄位並保留其他欄位、
    先寫暫存檔再整檔替換；寫入前重讀一次，若 CLI 在這期間已經換過就不覆蓋它的結果。
    2026-09-27 實測：換新後 CLI 仍登入、可正常請求，寫回的 refresh token 可再次換新。
    """
    try:
        with open(cred_path, encoding="utf-8") as f:
            original_text = f.read()
        data = json.loads(original_text)
        oauth = data["claudeAiOauth"]
        refresh_token = oauth["refreshToken"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "Claude token 已過期，且讀不到 refresh token，請在終端機執行 claude auth login"}
    scopes = oauth.get("scopes") or ["user:profile", "user:inference", "user:sessions:claude_code",
                                     "user:mcp_servers", "user:file_upload"]
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": refresh_token,
                       "client_id": CLAUDE_OAUTH_CLIENT_ID, "scope": " ".join(scopes)}).encode()
    req = urllib.request.Request(CLAUDE_OAUTH_TOKEN_URL, body,
                                 {"Content-Type": "application/json", "User-Agent": CLAUDE_CLI_UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            got = json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            code = json.loads(e.read()).get("error")
        except ValueError:
            code = None
        if code == "invalid_grant":
            return {"error": "Claude 登入已失效，請在終端機執行 claude auth login 重新登入"}
        return {"error": f"Claude token 更新失敗（HTTP {e.code}）"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"error": f"Claude token 更新失敗：{e}"}
    if not got.get("access_token"):
        return {"error": "Claude token 更新失敗：回應沒有新的 access token"}

    now_ms = time.time() * 1000
    new_oauth = dict(oauth)
    new_oauth["accessToken"] = got["access_token"]
    if got.get("refresh_token"):
        new_oauth["refreshToken"] = got["refresh_token"]
    if got.get("expires_in"):
        new_oauth["expiresAt"] = int(now_ms + got["expires_in"] * 1000)
    if got.get("refresh_token_expires_in"):
        new_oauth["refreshTokenExpiresAt"] = int(now_ms + got["refresh_token_expires_in"] * 1000)
    result = {"token": got["access_token"], "oauth": new_oauth}

    try:
        with open(cred_path, encoding="utf-8") as f:
            if f.read() != original_text:
                return result  # CLI 在這期間已經更新過憑證檔，保留它的版本；這次用我們換到的 token 就好
        with open(cred_path + ".splitrail-bak", "w", encoding="utf-8", newline="") as f:
            f.write(original_text)
        data["claudeAiOauth"] = new_oauth
        tmp = cred_path + ".splitrail-tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(data, separators=(",", ":")))  # 與原檔相同的緊湊格式
        os.replace(tmp, cred_path)
    except OSError as e:
        # 伺服器已經作廢舊的 refresh token，寫不回去 CLI 下次就得重新登入——一定要讓使用者看到
        print(f"⚠ Claude token 已更新但寫回憑證檔失敗：{e}；Claude Code CLI 可能需要重新登入（claude auth login）",
              file=sys.stderr)
    return result


def fetch_claude_quota():
    """查 Claude 訂閱額度（claude /usage 背後的 API）：5 小時窗與每週窗的使用率和重置時間。

    token 取自 Claude Code CLI 的 ~/.claude/.credentials.json；過期時由 refresh_claude_token 換新並寫回
    （桌面 App 不會更新這個檔）。任何失敗都回傳 error，不中斷整頁產生。
    """
    cred_path = os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")
    try:
        with open(cred_path, encoding="utf-8") as f:
            oauth = json.load(f)["claudeAiOauth"]
        token = oauth["accessToken"]
    except (OSError, ValueError, KeyError):
        return {"error": "找不到 Claude 憑證（~/.claude/.credentials.json）"}
    if not token:
        # refresh token 被拒後 CLI 會把兩個 token 清成空字串、expiresAt 設 0（2026-11-22 實測）
        return {"error": "Claude 登入已失效，請在終端機執行 claude auth login 重新登入"}
    if oauth.get("expiresAt") and time.time() * 1000 > oauth["expiresAt"] - 5 * 60 * 1000:
        refreshed = refresh_claude_token(cred_path)
        if "error" in refreshed:
            return refreshed
        token, oauth = refreshed["token"], refreshed["oauth"]
    headers = {
        "Authorization": "Bearer " + token,
        "anthropic-beta": "oauth-2025-04-20",
        # 額度重置券（cedar_ember）只回給 Claude Code 這個來源，其他 User-Agent 會得到
        # eligible:false, ineligible_reason:"surface"（2026-09-27 實測；OpenUsage 同樣寫死版本號）
        "User-Agent": CLAUDE_CLI_UA,
    }
    req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage?cedar_ember=1", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        return {"error": f"額度 API 回應 HTTP {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"error": f"額度 API 連線失敗：{e}"}
    windows = []
    # 分模型的每週額度（seven_day_opus／seven_day_sonnet）只在有分開限制的方案才有值，Pro 方案目前是 null
    # （2026-10-19 實測）；欄位一有值就自動多出額度條
    for key, label, secs in (("five_hour", "5 小時", 18000), ("seven_day", "每週", 604800),
                             ("seven_day_opus", "Opus 每週", 604800), ("seven_day_sonnet", "Sonnet 每週", 604800)):
        w = data.get(key) or {}
        if w.get("utilization") is None:
            continue
        windows.append({"label": label, "pct": w["utilization"], "resets_at": w.get("resets_at"), "secs": secs})
    if not windows:
        return {"error": "額度 API 回應中沒有 5 小時／每週額度資料"}
    return {"windows": windows, "grants": parse_claude_reset_grants(data.get("cedar_ember")),
            "breakdown": parse_claude_breakdown(data.get("seven_day_breakdown")),
            "plan": fetch_claude_plan(headers, oauth.get("subscriptionType"), oauth.get("rateLimitTier"))}


def parse_claude_breakdown(block):
    """每週用量依用途分（Claude Code、Chats、Cowork…），percent 是佔本週用量的比例，不是佔額度。沒有資料回傳 None。"""
    rows = [{"name": r.get("display_name") or r.get("key") or "?", "pct": r["percent"]}
            for r in (block or {}).get("rows") or [] if isinstance(r.get("percent"), (int, float))]
    return rows if any(r["pct"] > 0 for r in rows) else None


def parse_claude_reset_grants(block):
    """額度重置券（Anthropic 偶爾贈送，可清空 5 小時／每週窗）。沒有這個區塊回傳 None；

    不符資格算 0 張；已過期或用完的券略過（同 OpenUsage 的判斷）。
    """
    if not isinstance(block, dict):
        return None
    items = []
    if block.get("eligible"):
        now = datetime.datetime.now(datetime.timezone.utc)
        for g in block.get("grants") or []:
            left = int(g.get("resets_left") or 0)
            ends_at = g.get("ends_at")
            if left < 1:
                continue
            try:
                if ends_at and datetime.datetime.fromisoformat(ends_at) <= now:
                    continue
            except ValueError:
                pass
            items.append({"label": g.get("label") or g.get("id") or "額度重置", "left": left,
                          "ends_at": ends_at, "usable_now": bool(g.get("usable_now"))})
    return {"count": sum(i["left"] for i in items), "items": items}


def format_claude_plan(org_type, tier):
    """claude_max + default_claude_max_20x → "Max 20x"；claude_pro → "Pro"。"""
    if not org_type:
        return None
    name = org_type.removeprefix("claude_").replace("_", " ").title()
    m = re.search(r"\d+x", tier or "")
    return f"{name} {m.group(0)}" if m else name


def fetch_claude_plan(headers, stored_type, stored_tier):
    """方案名稱以即時 profile 為準（升級後不用重新登入就會更新）；查不到就退回憑證檔裡登入當時的方案。"""
    req = urllib.request.Request("https://api.anthropic.com/api/oauth/profile", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            org = json.load(resp).get("organization") or {}
        plan = format_claude_plan(org.get("organization_type"), org.get("rate_limit_tier"))
        if plan:
            return plan
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        pass
    return format_claude_plan(f"claude_{stored_type}" if stored_type else None, stored_tier)


def codex_windows(rl, prefix=None):
    """把 Codex 的 rate_limit（primary_window／secondary_window）換成額度條；prefix 是分模型額度的名稱。"""
    windows = []
    for w in ((rl or {}).get("primary_window"), (rl or {}).get("secondary_window")):
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        secs = w.get("limit_window_seconds") or 0
        reset_at = w.get("reset_at")
        windows.append({
            "label": f"{prefix} {window_label(secs)}" if prefix else window_label(secs),
            "pct": w["used_percent"],
            "resets_at": datetime.datetime.fromtimestamp(reset_at, datetime.timezone.utc).isoformat() if reset_at else None,
            "secs": secs,
            # 窗還沒開始計時：API 回報的重置時間永遠是「現在＋整個窗長」
            "not_started": w["used_percent"] == 0 and (w.get("reset_after_seconds") or 0) >= secs > 0,
        })
    return sorted(windows, key=lambda w: w["secs"])  # 短窗在上，跟 Claude 卡片同順序


def fetch_codex_quota():
    """查 Codex（ChatGPT 方案）額度：token 取自 Codex CLI 的 ~/.codex/auth.json。

    依窗長（limit_window_seconds）分辨 5 小時／每週，不依 primary/secondary 位置——
    Codex 有時會把剩下的每週窗搬進 primary（OpenUsage 文件記載的行為）。
    """
    auth_path = os.path.join(os.path.expanduser("~"), ".codex", "auth.json")
    try:
        with open(auth_path, encoding="utf-8") as f:
            tokens = json.load(f)["tokens"]
        headers = {
            "Authorization": "Bearer " + tokens["access_token"],
            "originator": "codex_cli_rs",
            "User-Agent": "codex_cli_rs",
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "找不到 Codex 憑證（~/.codex/auth.json）"}
    if tokens.get("account_id"):
        headers["chatgpt-account-id"] = tokens["account_id"]
    req = urllib.request.Request("https://chatgpt.com/backend-api/wham/usage", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"error": "Codex token 已失效，在終端機執行一次 codex 指令即可刷新"}
        return {"error": f"Codex 額度 API 回應 HTTP {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"error": f"Codex 額度 API 連線失敗：{e}"}
    windows = codex_windows(data.get("rate_limit"))
    if not windows:
        return {"error": "Codex 額度 API 回應中沒有額度窗資料"}
    # 個別模型的額外額度（additional_rate_limits）：目前 Plus 方案是 null（2026-10-19 實測），一有值就接在後面。
    # 每筆的欄位（limit_name／metered_feature／rate_limit）照 Codex CLI 原始碼的結構寫，尚未看過實際資料，未查證
    for extra in data.get("additional_rate_limits") or []:
        if isinstance(extra, dict):
            windows += codex_windows(extra.get("rate_limit"), extra.get("limit_name") or extra.get("metered_feature"))
    plan = data.get("plan_type")
    # 額度重置券：API 只給張數；有張數時再向 codex app-server 唯讀查詢到期日
    credits = data.get("rate_limit_reset_credits")
    grants = {"count": int(credits.get("available_count") or 0), "items": []} if isinstance(credits, dict) else None
    if grants and grants["count"] > 0:
        grants["items"] = fetch_codex_reset_credits()
    return {"windows": windows, "grants": grants,
            "plan": plan.capitalize() if isinstance(plan, str) and plan else None}


def parse_codex_reset_credits(block):
    """解析 codex app-server account/rateLimits/read 的 rateLimitResetCredits（純函式）。"""
    if not isinstance(block, dict):
        return []
    raw_credits = block.get("credits")
    if not isinstance(raw_credits, list):
        return []
    items = []
    for c in raw_credits:
        if not isinstance(c, dict) or c.get("status") != "available":
            continue
        if "expiresAt" not in c:
            continue
        exp = c.get("expiresAt")
        ends_at = None
        if exp is not None:
            if not isinstance(exp, (int, float)) or isinstance(exp, bool):
                continue
            try:
                ends_at = datetime.datetime.fromtimestamp(exp, tz=datetime.timezone.utc).astimezone().isoformat()
            except (OSError, OverflowError, ValueError):
                continue
        title = c.get("title")
        label = title if isinstance(title, str) and title.strip() else "Full reset"
        items.append({"label": label, "left": 1, "ends_at": ends_at, "usable_now": True})
    return items


def fetch_codex_reset_credits(timeout=8):
    """透過 codex app-server JSON Lines 唯讀取得重置券到期日；失敗或逾時回傳 []。"""
    exe = shutil.which("codex.cmd") or shutil.which("codex")
    if not exe:
        return []
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = None
    try:
        proc = subprocess.Popen(
            [exe, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
    except OSError:
        return []

    result_items = []
    def _worker():
        nonlocal result_items
        try:
            def send(obj):
                proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                proc.stdin.flush()

            def read_until(target_id):
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == target_id:
                        return msg
                return None

            send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "splitrail-dashboard", "version": "1.0"}}})
            if not read_until(1):
                return
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read", "params": {}})
            resp = read_until(2)
            if isinstance(resp, dict):
                block = (resp.get("result") or {}).get("rateLimitResetCredits")
                result_items = parse_codex_reset_credits(block)
        except (OSError, ValueError):
            pass

    t = threading.Thread(target=_worker, daemon=True)
    try:
        t.start()
        t.join(timeout=timeout)
        return result_items if not t.is_alive() else []
    finally:
        if proc is not None:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=flags,
                        timeout=5,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass


AGY_PROC_VBS = r'''Set wmi = GetObject("winmgmts:\\.\root\cimv2")
Set procs = wmi.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name LIKE 'language_server_%'")
For Each p In procs
  WScript.Echo p.ProcessId & "|" & p.CommandLine
Next
'''


# Windows 內建工具一律用完整路徑呼叫：用名稱呼叫時 Windows 會先找目前資料夾，可能誤執行同名的其他程式
SYSTEM32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")


def _run_text(cmd, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, encoding="mbcs", errors="replace", timeout=10, **kw).stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def find_antigravity_targets():
    """找 agy CLI / Antigravity IDE language server 開在 127.0.0.1 的埠。回傳 [(port, csrf_token 或 None)]。

    移植自 ai_usage_dashboard/server.js（Windows 實測過）：agy 1.4.2 起 CLI 也要 token 而外部拿不到（回 401，
    所以 CLI 改走 fetch_antigravity_cli_quota）；IDE 的
    language server 要帶啟動參數裡的 --csrf_token。用 cscript+WMI 讀命令列，因為 EDR 會擋子行程叫 powershell。
    """
    pid_token = {}
    tasklist = _run_text([os.path.join(SYSTEM32, "tasklist.exe"), "/FI", "IMAGENAME eq agy.exe", "/FO", "CSV", "/NH"])
    for m in re.finditer(r'"agy\.exe","(\d+)"', tasklist):
        pid_token[m[1]] = None
    # 每次用不重複的暫存檔名，執行完就刪除（固定檔名可能在寫入與執行之間被換掉）
    vbs = None
    try:
        fd, vbs = tempfile.mkstemp(prefix="splitrail-lsproc-", suffix=".vbs")
        with os.fdopen(fd, "w", newline="\r\n") as f:
            f.write(AGY_PROC_VBS)
        for line in _run_text([os.path.join(SYSTEM32, "cscript.exe"), "//nologo", vbs]).splitlines():
            pid, _, cmd = line.partition("|")
            tok = re.search(r"--csrf_token[= ]+([0-9a-fA-F-]+)", cmd)
            if pid.strip().isdigit() and tok:
                pid_token[pid.strip()] = tok[1]
    except OSError:
        pass
    finally:
        if vbs:
            try:
                os.remove(vbs)
            except OSError:
                pass
    if not pid_token:
        return []
    netstat = _run_text([os.path.join(SYSTEM32, "netstat.exe"), "-ano", "-p", "TCP"])
    return [(m[1], pid_token[m[2]])
            for m in re.finditer(r"^\s*TCP\s+127\.0\.0\.1:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$", netstat, re.M)
            if m[2] in pid_token]


def antigravity_windows(groups, name_key, frac_key, reset_key):
    """把 Antigravity 的 groups[].buckets[] 換成額度條。CLI 與本機服務的欄位名稱不同，由呼叫端指定。"""
    windows = []
    for g in groups:
        # 池：Gemini Models、Claude and GPT models（名稱照 OpenUsage 簡稱）；Gemini 4 Argon 另有獨立週額度
        name = g.get(name_key) or ""
        pool = ("Argon" if re.search("argon", name, re.I)
                else "Gemini" if re.search("gemini", name, re.I) else "Claude/GPT")
        pool_windows = []
        for b in g.get("buckets") or []:
            if b.get(frac_key) is None:
                continue
            secs = {"weekly": 604800, "daily": 86400}.get(b.get("window"), 18000)
            pct = round((1 - b[frac_key]) * 100, 1)
            pool_windows.append({
                "label": f"{pool} {window_label(secs)}",
                "pct": pct,
                "resets_at": b.get(reset_key),
                "secs": secs,
                # 5 小時窗沒用過時重置時間永遠是「現在＋5 小時」；每週窗照常倒數（同 OpenUsage）
                "not_started": pct == 0 and secs < 604800,
            })
        windows += sorted(pool_windows, key=lambda w: w["secs"])  # 短窗在上
    # Google 自家模型（Gemini、Argon）排在一起放前面，Claude/GPT 放後面；同組維持原本順序
    return sorted(windows, key=lambda w: w["label"].startswith("Claude/GPT"))


def fetch_antigravity_cli_quota():
    """用 `agy -p /usage --output-format json` 查額度：agy 不必開著、不跑 agent、不花額度（agy 1.4.2 實測）。

    agy 1.4.2 起本機服務要 CSRF token，而 CLI 的 token 只放在它自己開的子 shell 環境變數，外部讀不到，
    所以改走這個官方的唯讀指令。找不到 agy 或失敗時回傳 None，由呼叫端改讀 App 的本機服務。
    """
    agy = os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")
    if not os.path.isfile(agy):
        agy = shutil.which("agy")
    if not agy:
        return None
    try:
        out = subprocess.run([agy, "-p", "/usage", "--output-format", "json"], capture_output=True,
                             stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=30).stdout
        groups = ((json.loads(out).get("command") or {}).get("data") or {}).get("groups") or []
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return None
    windows = antigravity_windows(groups, "name", "remaining_fraction", "reset_time")
    return {"windows": windows} if windows else None


def fetch_antigravity_quota():
    """查 Antigravity 額度：先用 agy CLI 的 /usage；沒有 agy 時改讀執行中的 Antigravity App 本機服務。

    本機服務回應結構：response.groups[]（Gemini 池、其他模型池）各有 buckets[]（window、remainingFraction、resetTime）。
    """
    cli = fetch_antigravity_cli_quota()
    if cli:
        return cli
    targets = find_antigravity_targets()
    if not targets:
        return {"error": "抓不到 Antigravity 額度（agy CLI 查詢失敗，也沒有執行中的 Antigravity App）"}
    ctx = ssl._create_unverified_context()  # 本機 loopback 自簽憑證，只對 127.0.0.1 略過驗證
    # 僅限連本機 127.0.0.1 的 Antigravity language server（自簽憑證）；不得把這個 context 用在任何對外連線。
    body = json.dumps({"metadata": {"ideName": "antigravity", "extensionName": "antigravity",
                                    "locale": "en", "ideVersion": "1.0.0"}}).encode()
    for port, token in targets:
        headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
        if token:
            headers["X-Codeium-Csrf-Token"] = token
        req = urllib.request.Request(
            f"https://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
            body, headers)
        try:
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                groups = (json.load(resp).get("response") or {}).get("groups") or []
        except (urllib.error.URLError, OSError, ValueError, AttributeError):
            continue
        windows = antigravity_windows(groups, "displayName", "remainingFraction", "resetTime")
        if windows:
            return {"windows": windows}
    return {"error": "Antigravity 本機服務沒有回應額度資料"}


QUOTA_FETCHERS = {
    "Claude Code": fetch_claude_quota,
    "Codex CLI": fetch_codex_quota,
    "Antigravity CLI": fetch_antigravity_quota,
}


def build_providers(data, today, quotas=None):
    """整理成 HTML 用的每家資料：Today/Yesterday/30 Days 花費與 token（含分模型）、近 30 天每日趨勢。

    tokens 一律算 input+output+cached（實際處理量）；30 Days＝含今天往回 30 天。
    """
    days30 = [today - datetime.timedelta(days=i) for i in range(29, -1, -1)]
    periods = {"today": {today}, "yesterday": {today - datetime.timedelta(days=1)}, "last30": set(days30)}
    by_name = {item["analyzer_name"]: item for item in data.get("analyzer_stats", [])}
    names = [n for n in COLORS if n in by_name] + [n for n in by_name if n not in COLORS]
    providers = []
    for name in names:
        daily = by_name[name].get("daily_stats", {})
        per_day = {}
        for date_str, day in daily.items():
            try:
                per_day[datetime.date.fromisoformat(date_str)] = day
            except ValueError:
                continue
        spend = {}
        for key, dates in periods.items():
            p = {"cost": 0.0, "in": 0, "out": 0, "cached": 0, "models": {}}
            for d in dates:
                day = per_day.get(d)
                if not day:
                    continue
                s = day.get("stats", {})
                p["cost"] += s.get("costCents", 0) / 100
                p["in"] += s.get("inputTokens", 0)
                p["out"] += s.get("outputTokens", 0)
                p["cached"] += s.get("cachedTokens", 0)
                for model, m in (day.get("model_stats") or {}).items():
                    agg = p["models"].setdefault(model, {"cost": 0.0, "tokens": 0, "priced": False})
                    agg["cost"] += m.get("cost", 0)
                    agg["tokens"] += m.get("inputTokens", 0) + m.get("outputTokens", 0) + m.get("cachedTokens", 0)
                    agg["priced"] |= m.get("priced", bool(m.get("cost", 0)))
            p["tokens"] = p["in"] + p["out"] + p["cached"]
            models_list = []
            unpriced_tokens = 0
            for k, v in p["models"].items():
                unpriced = not v["priced"] and v["tokens"] > 0
                if unpriced:
                    unpriced_tokens += v["tokens"]
                models_list.append({
                    "name": k,
                    "cost": round(v["cost"], 2),  # 舊欄位保留美分格式，計算一律用原始金額
                    "raw_cost": v["cost"],
                    "tokens": v["tokens"],
                    "unpriced": unpriced,
                })
            p["models"] = sorted(models_list, key=lambda m: (m["raw_cost"], m["tokens"]), reverse=True)
            p["unpriced_tokens"] = unpriced_tokens
            spend[key] = p
        trend = []
        for d in days30:
            s = (per_day.get(d) or {}).get("stats", {})
            trend.append({"date": d.isoformat(),
                          "tokens": s.get("inputTokens", 0) + s.get("outputTokens", 0) + s.get("cachedTokens", 0)})
        providers.append({
            "name": name,
            "color": COLORS.get(name, DEFAULT_COLOR),
            "spend": spend,
            "trend": trend,
            "warning": by_name[name].get("warning", ""),
            "quota": (quotas[name] if quotas and name in quotas
                      else QUOTA_FETCHERS[name]() if name in QUOTA_FETCHERS else None),
        })
    return providers


# ---------- Antigravity 花費：自己讀本機對話資料庫（取代 splitrail 的 Antigravity 數字） ----------
# splitrail 3.10.1 把 token 欄位對錯（把 input 當 output、cache 當 input）、只讀 CLI 資料夾，數字不可用。
# 這裡照 OpenUsage／CrossUsage 的讀法：~/.gemini/antigravity*/conversations/**/*.db 的 gen_metadata 逐筆讀，
# data 為 protobuf：field 1 → field 4 = 用量（1 系統提示＋2 input＝計費 input、3 output、5 cache read），
# field 19 模型代號、21 顯示名稱，field 9 → 4 為時間（缺的話用 steps.metadata 的 field 1）。

# 美元／每百萬 token：(input, output, cache read)。來源：Google 官方價目頁
# https://ai.google.dev/gemini-api/docs/pricing（2026-09-28 核對，頁面更新於 2026-09-24）。
# 3.6～3.8 Flash 的優惠價到 2026-12-31，之後恢復原價；3.1 Pro 單次提示超過 20 萬 token 用較高單價。
GEMINI_PRICES = {
    "gemini-3.8-flash": [(datetime.date(2026, 12, 31), (0.75, 3.75, 0.075)), (None, (1.5, 7.5, 0.15))],
    "gemini-3.7-flash": [(datetime.date(2026, 12, 31), (0.75, 3.75, 0.075)), (None, (1.5, 7.5, 0.15))],
    "gemini-3.6-flash": [(datetime.date(2026, 12, 31), (0.75, 3.75, 0.075)), (None, (1.5, 7.5, 0.15))],
    "gemini-3.5-flash": [(None, (1.5, 9.0, 0.15))],
    "gemini-3.1-pro": [(None, (2.0, 12.0, 0.2))],
    # Gemini 4（2026-11-16 核對 aistudio.google.com/docs/pricing）：Argon 2026-12-01 起漲價；Hydrogen 無日期變動。
    # Neon、Carbon（2026-12-12 核對 aistudio.google.com/docs/pricing）；Carbon 12 月前的舊價未從官方頁查到，一律用現價。
    # Antigravity 紀錄裡的 gemini-4-argon-trial 沒有官方單價，比照 gemini-4-argon 計（推定）。
    "gemini-4-argon": [(datetime.date(2026, 11, 30), (2.0, 10.0, 0.1)), (None, (4.0, 20.0, 0.2))],
    "gemini-4-hydrogen": [(None, (1.5, 7.5, 0.075))],
    "gemini-4-neon": [(None, (3.0, 15.0, 0.15))],
    "gemini-4-carbon": [(None, (4.0, 20.0, 0.2))],
}
GEMINI_PRO_LONG_PROMPT = (200_000, (4.0, 18.0, 0.4))


def _pb_varint(b, i):
    result = shift = 0
    while True:
        c = b[i]
        i += 1
        result |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return result, i


def _pb_fields(b):
    """把 protobuf 位元組拆成 [(欄位號, wire type, 值)]；遇到壞資料就回傳已解出的部分。"""
    out, i = [], 0
    try:
        while i < len(b):
            key, i = _pb_varint(b, i)
            num, wt = key >> 3, key & 7
            if wt == 0:
                val, i = _pb_varint(b, i)
            elif wt == 2:
                n, i = _pb_varint(b, i)
                val, i = b[i:i + n], i + n
            elif wt == 1:
                val, i = b[i:i + 8], i + 8
            elif wt == 5:
                val, i = b[i:i + 4], i + 4
            else:
                return out
            out.append((num, wt, val))
    except IndexError:
        pass
    return out


def _pb_get(b, num, wt):
    return next((v for n, w, v in _pb_fields(b) if n == num and w == wt), None) if b else None


def gemini_canonical(model_id, label):
    """內部代號／顯示名稱 → 計價用模型名。優先看顯示名稱（使用者實際選的模型），
    因為同一個代號會對應不同版本，例如 gemini-3-flash-a 的顯示名稱是「Gemini 3.5 Flash」。"""
    m = re.fullmatch(r"(?i)Claude (Opus|Sonnet) 5\.5(?: \((?:Low|Medium|High)\))?", label or "")
    if m:
        return f"claude-{m.group(1).lower()}-5-5"
    m = re.match(r"(?i)^Gemini (3\.[5-8]) Flash\b", label or "")
    if m:
        return f"gemini-{m.group(1)}-flash"
    if re.match(r"(?i)^Gemini 3\.1 Pro\b", label or ""):
        return "gemini-3.1-pro"
    m = re.match(r"(?i)^Gemini 4 (Argon|Hydrogen|Neon|Carbon)\b", label or "") or re.match(r"^gemini-4-(argon|hydrogen|neon|carbon)\b", model_id or "")
    if m:
        return f"gemini-4-{m.group(1).lower()}"
    m = re.match(r"^gemini-(3\.[5-8])-flash\b", model_id or "")
    if m:
        return f"gemini-{m.group(1)}-flash"
    if re.match(r"^gemini-(3\.1-pro|pro-(default|agent))\b", model_id or ""):
        return "gemini-3.1-pro"
    m = re.fullmatch(r"(claude-(?:opus|sonnet)-5-5)(?:-(?:low|medium|high))?", model_id or "")
    if m:
        return m.group(1)
    return model_id or label or "unknown"


def gemini_cost(model, day, inp, out, cache):
    if model == "claude-opus-5-5":
        price = (4.0, 20.0, 0.2)  # claude-api skill，2026-12-12 核對
    elif model == "claude-sonnet-5-5":
        price = CLAUDE_FALLBACK_PRICES[model]
    else:
        tiers = GEMINI_PRICES.get(model)
        if not tiers:
            return None  # 沒有單價：token 照算，花費不計，模型名稱會出現在分模型明細裡
        price = next(p for until, p in tiers if until is None or day <= until)
    if model == "gemini-3.1-pro" and inp + cache > GEMINI_PRO_LONG_PROMPT[0]:
        price = GEMINI_PRO_LONG_PROMPT[1]
    return (inp * price[0] + out * price[1] + cache * price[2]) / 1_000_000


def _file_sig(*paths):
    """檔案的 (修改時間, 大小) 簽章，用來判斷快取是否還有效；檔案不存在記為 None。"""
    sig = []
    for p in paths:
        try:
            st = os.stat(p)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


# 每個檔案上次的解析結果 {路徑: (簽章, 結果)}。--serve／--loop 時程式常駐，沒變動的舊紀錄檔不必每次重讀
_ANTIGRAVITY_DB_CACHE = {}
_CODEX_SESSION_CACHE = {}


def parse_antigravity_db(db):
    """讀一個對話 db，回傳 [(日期, 模型, input, output, cache)]；讀不了回傳 None。"""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        cols = [r[1] for r in con.execute("PRAGMA table_info(steps)")]
        step_meta = dict(con.execute("SELECT idx, metadata FROM steps")) if "metadata" in cols else {}
        rows = con.execute("SELECT idx, data FROM gen_metadata WHERE data IS NOT NULL").fetchall()
        con.close()
    except sqlite3.Error:
        return None
    records = []
    for idx, data in rows:
        event = _pb_get(data, 1, 2)
        usage = _pb_get(event, 4, 2)
        if not usage:
            continue
        u = {n: v for n, w, v in _pb_fields(usage) if w == 0}
        inp, out, cache = u.get(1, 0) + u.get(2, 0), u.get(3, 0), u.get(5, 0)
        if not (u.get(2) or out or cache):
            continue  # 只有系統提示數的簿記紀錄，不是一次生成（同 OpenUsage）
        ts = _pb_get(_pb_get(_pb_get(event, 9, 2), 4, 2), 1, 0) or _pb_get(_pb_get(step_meta.get(idx), 1, 2), 1, 0)
        if not ts:
            continue
        model_id = (_pb_get(event, 19, 2) or b"").decode("utf-8", "replace")
        label = (_pb_get(event, 21, 2) or b"").decode("utf-8", "replace")
        records.append((datetime.datetime.fromtimestamp(ts).date(), gemini_canonical(model_id, label), inp, out, cache))
    return records


def _antigravity_cache_path():
    return os.path.join(SCRIPT_DIR, "splitrail-cache.json")


def load_antigravity_cache():
    """載入上次存的解讀結果。本程式改過（單價、解析方式可能不同）就整份作廢；檔案不存在或壞掉當作沒有。"""
    try:
        with open(_antigravity_cache_path(), encoding="utf-8") as f:
            saved = json.load(f)
        if saved["script"] != repr(_file_sig(os.path.abspath(__file__))):
            return {}
        return {db: (sig, [(datetime.date.fromisoformat(day), *rest) for day, *rest in records])
                for db, (sig, records) in saved["files"].items()}
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        return {}


def save_antigravity_cache(cache):
    """存到磁碟，下次啟動只需重讀有變的對話；存不了就算了，不影響結果。"""
    path = _antigravity_cache_path()
    temp_path = f"{path}.{os.getpid()}.tmp"
    files = {db: (sig, [(r[0].isoformat(), *r[1:]) for r in records]) for db, (sig, records) in cache.items()}
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump({"script": repr(_file_sig(os.path.abspath(__file__))), "files": files}, f, ensure_ascii=False)
        os.replace(temp_path, path)
    except OSError:
        pass


def scan_antigravity_daily():
    """回傳 (daily, 對話數)：daily 與 splitrail daily_stats 同形狀 {日期: {"stats", "model_stats"}}；
    每個 .db 是一段對話。讀不了的 db 略過。"""
    daily, conversations = {}, set()
    root = os.path.join(os.path.expanduser("~"), ".gemini")
    if not _ANTIGRAVITY_DB_CACHE:
        _ANTIGRAVITY_DB_CACHE.update(load_antigravity_cache())
    changed = False
    for db in glob.glob(os.path.join(root, "antigravity*", "conversations", "**", "*.db"), recursive=True):
        sig = repr(_file_sig(db, db + "-wal"))  # 新寫入可能還在 -wal 檔、主檔沒變，兩個都要比
        cached = _ANTIGRAVITY_DB_CACHE.get(db)
        if cached and cached[0] == sig:
            records = cached[1]
        else:
            records = parse_antigravity_db(db)
            if records is None:
                continue
            _ANTIGRAVITY_DB_CACHE[db] = (sig, records)
            changed = True
        for day, model, inp, out, cache in records:
            conversations.add(db)
            cost = gemini_cost(model, day, inp, out, cache)
            d = daily.setdefault(day.isoformat(), {"stats": {}, "model_stats": {}})
            for target in (d["stats"], d["model_stats"].setdefault(model, {"model": model})):
                target["inputTokens"] = target.get("inputTokens", 0) + inp
                target["outputTokens"] = target.get("outputTokens", 0) + out
                target["cachedTokens"] = target.get("cachedTokens", 0) + cache
            d["stats"]["costCents"] = d["stats"].get("costCents", 0) + (cost or 0.0) * 100
            m = d["model_stats"][model]
            m["priced"] = cost is not None
            m["cost"] = m.get("cost", 0) + (cost or 0.0)
    if changed:
        save_antigravity_cache(_ANTIGRAVITY_DB_CACHE)
    return daily, len(conversations)


# ---------- Codex 花費：自己讀 ~/.codex/sessions（取代 splitrail 的 Codex 數字） ----------
# splitrail 一律用標準價、不處理 fork／subagent 子 session 重播父 session 的 token 歷史、沒有 272K 長 context 單價。
# 子 session 重播的處理方式也跟 OpenUsage／CrossUsage／Pane 不同，見 parse_codex_session。
# 這裡照 OpenUsage／CrossUsage／Pane 的做法補上。reasoning 不另外加到 output：本機紀錄 5,109 筆 reasoning>0 的回合
# 全部是 total_tokens = input + output，reasoning 已包含在 output 內（2026-09-28 實測）。
# 與 Pane 的 spend_cache 逐模型對照（2026-09-28）：terra、astra 完全一致；sol 差在單價（Pane 用原價）；
# Pane 另把子 session 重播的父 session 歷史算成 gpt-5（重複計算），這裡不會。

# 美元／每百萬 token：(input, cache read, output, 超過 272K 時的 (input, cache, output), fast 倍率)。
# 來源：OpenAI 官方模型頁 developers.openai.com/api/docs/models/<model>（2026-09-28 核對）。
# gpt-5.6-sol 用原價 5/0.5/30（官方頁目前的促銷價 4/0.4/20 未載明開始日期；使用者裁定用原價，與 Pane／OpenUsage 一致）。
# fast（原 priority，2026-07-30 改名）倍率：gpt-6-astra 官方頁寫 2 倍；gpt-5.5 2.5 倍、5.6 系列 2 倍取自
# OpenUsage／CrossUsage 的對照表（5.6 系列官方頁未寫，未查證）。
CODEX_PRICES = {
    # 2026-12-13 核對官方模型頁
    "gpt-6-luna": (0.1, 0.01, 0.5, (0.2, 0.02, 0.75), 2.0),
    "gpt-6.3-astra": (8.0, 0.4, 40.0, (16.0, 0.8, 60.0), 2.0),
    # gpt-6.2-sol（2026-12-12 核對官方模型頁）
    "gpt-6.2-sol": (2.0, 0.1, 10.0, (4.0, 0.2, 15.0), 2.0),
    # gpt-6 系列（2026-11-16 核對官方模型頁；長 context 依頁面「input／cache 2 倍、output 1.5 倍」換算，fast 2 倍）
    "gpt-6-sol": (2.0, 0.2, 10.0, (4.0, 0.4, 15.0), 2.0),
    "gpt-6.1-sol": (2.0, 0.1, 10.0, (4.0, 0.2, 15.0), 2.0),
    "gpt-6.1-terra": (1.0, 0.05, 5.0, (2.0, 0.1, 7.5), 2.0),
    "gpt-6-astra": (10.0, 1.0, 50.0, (20.0, 2.0, 75.0), 2.0),
    "gpt-5.6-sol": (5.0, 0.5, 30.0, (10.0, 1.0, 45.0), 2.0),
    "gpt-5.6-terra": (2.0, 0.2, 12.0, (4.0, 0.4, 18.0), 2.0),
    "gpt-5.6-luna": (0.2, 0.02, 1.2, (0.4, 0.04, 1.8), 2.0),
    "gpt-5.5": (5.0, 0.5, 30.0, (10.0, 1.0, 45.0), 2.5),
}
CODEX_LONG_CONTEXT_TOKENS = 272_000
# 紀錄裡沒有實際模型的特殊名稱：auto-review 依 ccusage／Pane 的對照表推定 2026-04-23 起為 gpt-5.5（推定，未查證）；
# gpt-reserve 依 OpenUsage 文件以 gpt-5.6-luna 計價。分模型明細仍顯示原名。
CODEX_PRICING_ALIAS = {"codex-auto-review": "gpt-5.5", "gpt-reserve": "gpt-5.6-luna"}


def codex_pricing_model(model):
    base = CODEX_PRICING_ALIAS.get(model, model)
    base = re.sub(r"-(\d{4}-\d{2}-\d{2}|\d{8})$", "", base)  # 去掉日期版號
    fast = base.endswith("-fast")
    base = base.removesuffix("-fast")
    base = re.sub(r"-(none|minimal|low|medium|high|xhigh|max|ultra)$", "", base)  # 去掉推理強度後綴
    return base, fast


def codex_event_cost(model, inp, cached, out, is_fast):
    base, alias_fast = codex_pricing_model(model)
    price = CODEX_PRICES.get(base)
    if not price:
        return None
    rin, rcache, rout, long_rates, fast_mult = price
    if inp > CODEX_LONG_CONTEXT_TOKENS:  # 單次請求 input（含 cache）超過 272K，整個請求用長 context 單價
        rin, rcache, rout = long_rates
    cost = ((inp - cached) * rin + cached * rcache + out * rout) / 1_000_000
    return cost * (fast_mult if is_fast or alias_fast else 1)


def _iso_to_local_date(text):
    try:
        return datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00")).astimezone().date()
    except (ValueError, AttributeError):
        return None


def _codex_is_child_session(payload):
    """fork 或 subagent 產生的子 session：開頭會重播父 session 的 token 歷史，這段不能重複計費。"""
    source = payload.get("source")
    return bool(payload.get("forked_from_id") or payload.get("parent_thread_id")
                or payload.get("thread_source") == "subagent"
                or (isinstance(source, dict) and source.get("subagent")))


def _codex_usage(u):
    return {k: int(u.get(k) or 0) for k in
            ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")}


def _decompress_codex_session(path):
    """解壓到記憶體；外部程式逾時時由 subprocess.run 結束並回收。"""
    try:
        from compression import zstd
    except ImportError:
        pass
    else:
        try:
            with open(path, "rb") as f:
                return zstd.decompress(f.read())
        except (zstd.ZstdError, EOFError):
            pass

    try:
        import zstandard
    except ImportError:
        pass
    else:
        try:
            with open(path, "rb") as f:
                remaining = f.read()
            frames = []
            decoder = zstandard.ZstdDecompressor()
            while remaining:
                frame = decoder.decompressobj()
                frames.append(frame.decompress(remaining))
                if not frame.eof:
                    raise EOFError("Zstandard frame is incomplete")
                remaining = frame.unused_data
            if frames:
                return b"".join(frames)
        except (zstandard.ZstdError, EOFError):
            pass

    executable = shutil.which("zstd")
    if executable is None:
        raise FileNotFoundError("zstd")
    return subprocess.run(
        [executable, "-dc", "--", os.path.abspath(path)], check=True, timeout=30,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def parse_codex_session(path):
    """讀一個 Codex session 檔，回傳 (是否為子 session, [(累計值簽章, 日期, 模型, input, cached, output, reasoning, is_fast)])。

    子 session（fork／subagent）開頭會把父 session 的 token 歷史原封不動重播一遍，而且重播可能出現在子 session
    自己的 task_started 之後（2026-09-28 實測），所以不能靠 task_started 判斷重播結束（Pane／CrossUsage 的做法，
    會把重播算兩次）。改為：累計值簽章交給呼叫端跨檔案去重；子 session 在第一個 turn_context 之前的紀錄沒有模型、
    必定是重播，直接略過（也涵蓋父 session 檔案已刪除的情況）。
    """
    events = []
    prev_totals, current_model, is_fast, is_child, saw_meta = None, None, False, False, False
    markers = ('"turn_context"', '"session_meta"', '"thread_settings_applied"', '"token_count"')
    if path.endswith(".zst"):
        f = io.TextIOWrapper(io.BytesIO(_decompress_codex_session(path)), encoding="utf-8", errors="replace")
    else:
        f = open(path, encoding="utf-8", errors="replace")
    with f:
        for line in f:
            if not any(m in line for m in markers):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            typ, p = obj.get("type"), obj.get("payload") or {}
            if not isinstance(p, dict):
                continue
            if typ == "turn_context":
                current_model = p.get("model") or p.get("model_name") or current_model
                continue
            if typ == "session_meta":
                if not saw_meta:
                    saw_meta = True
                    is_child = _codex_is_child_session(p)
                continue
            if typ != "event_msg":
                continue
            ptype = p.get("type")
            if ptype == "thread_settings_applied":
                tier = ((p.get("thread_settings") or {}).get("service_tier") or p.get("service_tier") or "").strip()
                if tier:
                    is_fast = tier in ("fast", "priority")
                continue
            if ptype != "token_count":
                continue
            day = _iso_to_local_date(obj.get("timestamp"))
            info = p.get("info") or {}
            totals = _codex_usage(info["total_token_usage"]) if info.get("total_token_usage") else None
            if day is None or (totals and totals == prev_totals):
                continue
            if info.get("last_token_usage"):
                u = _codex_usage(info["last_token_usage"])
            elif totals:
                base = prev_totals or {}
                u = {k: max(v - base.get(k, 0), 0) for k, v in totals.items()}
            else:
                continue
            if totals:
                prev_totals = totals
            if not (u["input_tokens"] or u["cached_input_tokens"] or u["output_tokens"]):
                continue
            model = p.get("model") or info.get("model") or current_model
            if is_child and not model:
                continue  # 子 session 還沒有自己的回合：父 session 的重播
            signature = tuple(sorted(totals.items())) if totals else None
            cached = min(u["cached_input_tokens"], u["input_tokens"])
            events.append((signature, day, model or "unknown", u["input_tokens"], cached, u["output_tokens"],
                           u["reasoning_output_tokens"], is_fast))
    return is_child, events


def parse_codex_session_cached(path):
    """同 parse_codex_session，但檔案沒變動（修改時間與大小相同）就沿用上次的結果。"""
    sig = _file_sig(path)
    cached = _CODEX_SESSION_CACHE.get(path)
    if sig[0] is not None and cached and cached[0] == sig:
        return cached[1]
    result = parse_codex_session(path)
    if sig[0] is not None:
        _CODEX_SESSION_CACHE[path] = (sig, result)
    return result


def _codex_cache_path():
    return os.path.join(SCRIPT_DIR, "splitrail-codex-cache.json")


def load_codex_cache():
    try:
        with open(_codex_cache_path(), encoding="utf-8") as f:
            saved = json.load(f)
        if saved["script"] != repr(_file_sig(os.path.abspath(__file__))):
            return {}
        cache = {}
        for path, (sig, (is_child, records)) in saved["files"].items():
            if not (path.endswith(".jsonl.zst") and isinstance(sig, str)
                    and type(is_child) is bool and isinstance(records, list)):
                return {}
            events = []
            for signature, day, model, inp, cached, out, reasoning, fast in records:
                if not isinstance(model, str) or type(fast) is not bool:
                    return {}
                if any(type(n) is not int for n in (inp, cached, out, reasoning)):
                    return {}
                if signature is not None:
                    if not isinstance(signature, list) or any(
                        not isinstance(k, str) or type(v) is not int for k, v in signature
                    ):
                        return {}
                    signature = tuple((k, v) for k, v in signature)
                events.append((signature, datetime.date.fromisoformat(day), model, inp, cached, out, reasoning, fast))
            cache[path] = (sig, (is_child, events))
        return cache
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return {}


def save_codex_cache(cache):
    path = _codex_cache_path()
    files = {
        name: (sig, (is_child, [(signature, day.isoformat(), *rest) for signature, day, *rest in events]))
        for name, (sig, (is_child, events)) in cache.items()
    }
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=os.path.dirname(os.path.abspath(path)),
                                         prefix=os.path.basename(path) + ".", suffix=".tmp") as f:
            temp_path = f.name
            json.dump({"script": repr(_file_sig(os.path.abspath(__file__))), "files": files}, f, ensure_ascii=False)
        os.replace(temp_path, path)
    except OSError:
        pass


def _parse_compressed_codex_session(path):
    try:
        return parse_codex_session(path)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return None


def codex_read_warning(failures, today):
    cutoff = today - datetime.timedelta(days=29)
    count = 0
    for path in failures:
        match = re.match(r"rollout-(\d{4}-\d{2}-\d{2})(?:T|[.-]|$)", os.path.basename(path))
        try:
            day = datetime.date.fromisoformat(match[1]) if match else None
        except ValueError:
            day = None
        count += day is None or day >= cutoff
    return f"有 {count} 個舊紀錄讀不到，近 30 天可能少算" if count else ""


def codex_events(*, failures=None):
    """所有 Codex 回合，跨檔案去重後回傳 [(日期, 模型, input, cached, output, reasoning, is_fast)] 與對話數。

    sessions 與 archived_sessions 以檔名去重；同一個累計值簽章只算第一次出現，先處理一般 session 再處理子 session，
    讓重播的用量歸給父 session（模型資訊也是父 session 的）。
    """
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    files, compressed = {}, set()
    for sub in ("sessions", "archived_sessions"):  # sessions 優先
        for extension in ("*.jsonl", "*.jsonl.zst"):  # 同一目錄內優先採用未壓縮紀錄
            for path in glob.glob(os.path.join(home, sub, "**", extension), recursive=True):
                files.setdefault(os.path.basename(path).removesuffix(".zst"), path)
                if path.endswith(".zst"):
                    compressed.add(path)

    previous = load_codex_cache()
    cache = {path: entry for path, entry in previous.items() if path in compressed}
    parsed, pending = {}, []
    for path in sorted(files.values()):
        source = path
        if not source.endswith(".zst"):
            try:
                parsed[path] = parse_codex_session_cached(source)
                continue
            except FileNotFoundError:
                source += ".zst"  # 列檔後可能剛好被 Codex 壓縮
                if not os.path.isfile(source):
                    continue
            except OSError:
                continue
        sig = repr(_file_sig(source))
        cached = cache.get(source)
        if cached and cached[0] == sig:
            parsed[path] = cached[1]
        else:
            pending.append((path, source, sig))

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = pool.map(_parse_compressed_codex_session, (source for _, source, _ in pending))
            for (path, source, sig), result in zip(pending, results):
                if result is None:
                    cache.pop(source, None)
                    if failures is not None:
                        failures.append(source)
                    continue
                parsed[path] = result
                if sig == repr(_file_sig(source)):
                    cache[source] = (sig, result)
    if cache != previous:
        save_codex_cache(cache)

    seen, out, conversations = set(), [], 0
    for _is_child, events in sorted((parsed[path] for path in sorted(parsed)), key=lambda r: r[0]):
        kept = 0
        for signature, *event in events:
            if signature is not None:
                if signature in seen:
                    continue
                seen.add(signature)
            out.append(tuple(event))
            kept += 1
        conversations += kept > 0
    return out, conversations


def scan_codex_daily(*, failures=None):
    """回傳 (daily, 對話數)，daily 與 splitrail daily_stats 同形狀。"""
    events, conversations = codex_events(failures=failures)
    daily = {}
    for day, model, inp, cached, out, reasoning, is_fast in events:
        cost = codex_event_cost(model, inp, cached, out, is_fast)
        d = daily.setdefault(day.isoformat(), {"stats": {}, "model_stats": {}})
        for target in (d["stats"], d["model_stats"].setdefault(model, {"model": model})):
            target["inputTokens"] = target.get("inputTokens", 0) + inp - cached  # 與 splitrail 相同：input 不含 cache
            target["cachedTokens"] = target.get("cachedTokens", 0) + cached
            target["outputTokens"] = target.get("outputTokens", 0) + out
            target["reasoningTokens"] = target.get("reasoningTokens", 0) + reasoning
        d["stats"]["costCents"] = d["stats"].get("costCents", 0) + (cost or 0.0) * 100
        m = d["model_stats"][model]
        m["priced"] = cost is not None
        m["cost"] = m.get("cost", 0) + (cost or 0.0)
    return daily, conversations


# splitrail 3.10.1 沒有單價、花費記為 0 的 Claude 模型，由這裡補算。
# 美元／每百萬 token：(input, output, cache read)；cache 寫入照 splitrail 對 Opus 5.5 的算法用 input 的 1.25 倍（5 分鐘快取價）。
# 來源：claude-api skill 模型表（快取日 2026-11-03，2026-11-16 核對）。Haiku 5.5 的 cache read 表上沒寫，
# 照一般 0.1 倍推定；Haiku 單次提示超過 100K 的較高單價無法從每日彙總判斷，一律用一般單價。
CLAUDE_FALLBACK_PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.2),
    "claude-sonnet-5-5": (2.0, 10.0, 0.1),
    "claude-haiku-5-5": (0.1, 0.5, 0.01),
}


def fill_claude_costs(data):
    """把 splitrail 算成 0 的 Claude 模型花費補上（splitrail 有算的不動）。"""
    for a in data.get("analyzer_stats", []):
        if a.get("analyzer_name") != "Claude Code":
            continue
        for day in (a.get("daily_stats") or {}).values():
            for name, m in (day.get("model_stats") or {}).items():
                price = CLAUDE_FALLBACK_PRICES.get(name)
                if not price or m.get("cost"):
                    continue
                rin, rout, rread = price
                cost = (m.get("inputTokens", 0) * rin + m.get("outputTokens", 0) * rout
                        + m.get("cacheCreationTokens", 0) * rin * 1.25 + m.get("cacheReadTokens", 0) * rread) / 1_000_000
                m["cost"] = cost
                m["priced"] = True
                stats = day.setdefault("stats", {})
                stats["costCents"] = stats.get("costCents", 0) + cost * 100


def replace_analyzer_daily(data, name, daily, conversations, *, warning=""):
    """用自己算的每日資料取代 splitrail 的結果；有資料或讀取警示才留卡片。"""
    stats = data.get("analyzer_stats", [])
    entry = {"analyzer_name": name, "daily_stats": daily, "num_conversations": conversations}
    if warning:
        entry["warning"] = warning
    pos = next((i for i, a in enumerate(stats) if a.get("analyzer_name") == name), None)
    if pos is None:
        stats.append(entry)
    else:
        stats[pos] = entry  # 原地替換，保持工具的顯示順序
    if not daily and not warning:
        stats.remove(entry)
    data["analyzer_stats"] = stats


def summarize(data, today):
    yesterday = today - datetime.timedelta(days=1)
    last7 = today - datetime.timedelta(days=6)  # 含今天共 7 天
    last30 = today - datetime.timedelta(days=29)  # 含今天共 30 天，與網頁的 30 Days 一致
    rows = []
    for item in data.get("analyzer_stats", []):
        name = item["analyzer_name"]
        daily = item.get("daily_stats", {})
        total_cost = last7_cost = last30_cost = today_cost = yesterday_cost = 0
        total_in = total_out = total_cached = total_tool = 0
        active_days = 0
        period_tokens = {
            "today": [0, 0, 0],
            "yesterday": [0, 0, 0],
            "last30": [0, 0, 0],
        }
        for date_str, day in daily.items():
            s = day.get("stats", {})
            cost = s.get("costCents", 0)
            in_tok = s.get("inputTokens", 0)
            out_tok = s.get("outputTokens", 0)
            cached_tok = s.get("cachedTokens", 0)
            if cost or in_tok or out_tok:
                active_days += 1
            total_cost += cost
            total_in += in_tok
            total_out += out_tok
            total_cached += cached_tok
            total_tool += s.get("toolCalls", 0)
            try:
                d = datetime.date.fromisoformat(date_str)
            except ValueError:
                continue
            if d == today:
                today_cost += cost
                period_tokens["today"] = [in_tok, out_tok, cached_tok]
            if d == yesterday:
                yesterday_cost += cost
                period_tokens["yesterday"] = [in_tok, out_tok, cached_tok]
            if d >= last7:
                last7_cost += cost
            if d >= last30:
                last30_cost += cost
                for i, v in enumerate((in_tok, out_tok, cached_tok)):
                    period_tokens["last30"][i] += v
        rows.append({
            "name": name,
            "color": COLORS.get(name, DEFAULT_COLOR),
            "conversations": item.get("num_conversations", 0),
            "active_days": active_days,
            "total_cost": total_cost / 100,
            "last7_cost": last7_cost / 100,
            "last30_cost": last30_cost / 100,
            "today_cost": today_cost / 100,
            "yesterday_cost": yesterday_cost / 100,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cached_tokens": total_cached,
            "tool_calls": total_tool,
            "period_tokens": period_tokens,
        })
    return rows


def print_table(rows, today):
    print(f"=== AI CLI 用量彙總（{today.isoformat()}，估算值非官方帳單）===\n")
    header = f"{'工具':<18}{'對話數':>8}{'活動天數':>8}{'累計$':>12}{'近7天$':>12}{'近30天$':>12}{'今日$':>10}"
    print(header)
    print("-" * len(header))
    for r in rows:
        print(
            f"{r['name']:<18}{r['conversations']:>8}{r['active_days']:>8}"
            f"{r['total_cost']:>12.2f}{r['last7_cost']:>12.2f}"
            f"{r['last30_cost']:>12.2f}{r['today_cost']:>10.2f}"
        )
    print()
    for r in rows:
        print(
            f"[{r['name']}] tokens in/out/cached: "
            f"{r['input_tokens']:,}/{r['output_tokens']:,}/{r['cached_tokens']:,}"
            f" | tool calls: {r['tool_calls']:,}"
        )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="300">
<title>AI 用量總覽</title>
<style>
  @font-face { font-family: "NarrowDot"; src: local("Segoe UI"); unicode-range: U+B7; }
  :root { color-scheme: dark; --blue: #CFCECB; --yellow: #E0A93F; --red: #E5625E; }
  body {
    margin: 0; padding: 24px 16px; box-sizing: border-box; min-height: 100vh;
    background: #121213; color: #F0EFED;
    font-family: "NarrowDot", "Noto Sans TC", "Segoe UI", "Microsoft JhengHei", sans-serif; line-height: 1.35;
    font-variant-numeric: tabular-nums;
  }
  #advice {
    width: 100%; max-width: 380px; margin: 0 auto 10px; box-sizing: border-box;
    background: #1C1C1E; border-radius: 12px; padding: 8px 14px;
    display: flex; align-items: center; gap: 8px 12px; flex-wrap: wrap;
  }
  #advice:empty { display: none; }
  .advice-pick { font-size: 15px; font-weight: 600; color: #F0EFED; }
  .advice-why { font-size: 13px; color: #BDBCB9; }
  .advice-alt { font-size: 13px; color: #9B9A97; }
  .advice-grant {
    font-size: 12px; color: #F0EFED; background: #2A2A2D;
    padding: 3px 10px; border-radius: 999px; white-space: nowrap;
  }
  .stack { width: 100%; max-width: 380px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
  #snapshotNotice { color: var(--yellow); font-size: 13px; text-align: center; margin-bottom: 8px; }
  #snapshotNotice:empty { display: none; }
  .card { background: #1C1C1E; border: 1px solid transparent; border-radius: 14px; padding: 16px 18px 14px; }
  .info { color: #BDBCB9; font-size: 13px; cursor: help; }
  .tabs { display: flex; background: #121213; border-radius: 9px; padding: 3px; }
  .tab, .detail-btn, .back-btn {
    border: 0; border-radius: 7px; font: inherit; color: #CFCECB; cursor: pointer;
    padding: 5px 9px; background: #2E2E31; white-space: nowrap;
  }
  .tab { flex: 1; background: transparent; }
  .tab.active, .detail-btn:hover, .back-btn:hover { background: #3A3A3D; color: #F0EFED; }
  .tab:focus-visible, .more:focus-visible, .detail-btn:focus-visible, .back-btn:focus-visible, .info:focus-visible {
    outline: 2px solid var(--blue); outline-offset: 2px;
  }
  .intro .bar .fill { transform-origin: left center; animation: bar-grow .5s ease-out both; }
  @keyframes bar-grow { from { transform: scaleX(0); } to { transform: scaleX(1); } }
  @keyframes pulse-text { 0%, 100% { color: #E5625E; } 50% { color: #FF9A94; } }
  @keyframes pulse-bar { 0%, 100% { opacity: 1; } 50% { opacity: .5; } }
  .dot { width: 8px; height: 8px; border-radius: 50%; margin-right: 8px; flex: none; }
  #quota { display: grid; grid-template-columns: 1fr; gap: 14px; }
  #quota.card { background: none; border: 0; padding: 0; }
  .pool {
    display: flex; flex-direction: column; min-width: 0; padding: 16px 18px; border-radius: 14px;
    background: #1C1C1E;
  }
  .pool.pick { box-shadow: inset 0 0 0 2px #F0EFED; }
  .pool-name { display: flex; align-items: center; font-size: 15px; font-weight: 600; white-space: nowrap; }
  .pool-badge {
    margin-left: auto; flex: none; font-size: 11px; font-weight: 600; padding: 2px 8px 2px 10px;
    border-radius: 999px; white-space: nowrap;
  }
  .pool-badge.pick { background: #F0EFED; color: #121213; }
  .pool-badge.soon { background: #2E2E31; color: #F0EFED; }
  .pool-badge.warn { background: rgba(224,169,63,0.16); color: var(--yellow); }
  .pool-badge.danger { background: rgba(229,98,94,0.18); color: var(--red); }
  .pool-badge.stale { background: #262628; color: #9B9A97; }
  .pool-note { color: #9B9A97; font-size: 11px; margin-top: 2px; }
  .pool-error { color: var(--yellow); font-size: 13px; margin-top: 12px; overflow-wrap: anywhere; }
  .use { margin-top: 14px; }
  .use-label { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; font-size: 13px; color: #BDBCB9; }
  .use-warn { font-size: 13px; min-height: 1.35em; display: inline-flex; align-items: center; gap: 4px; }
  .use-warn svg { flex: none; }
  .use-warn.soon { color: #F0EFED; }
  .use-reset.soon-reset { font-weight: 700; }
  .use-val { font-weight: 600; line-height: 1.2; }
  .use-val.full { color: var(--red); }
  .use-val.full.breathe { animation: pulse-text 2.4s ease-in-out 2; }
  .use-val.stale { color: #9B9A97; }
  .use-reset { font-size: 15px; font-weight: 500; }
  .use-at { font-size: 12px; color: #9B9A97; }
  /* 主要額度（5 小時）：圓環；窄螢幕時重置時間在右邊，寬螢幕時在下面 */
  .use.main { display: flex; align-items: center; gap: 18px; }
  .ring { position: relative; flex: none; width: 124px; height: 124px; }
  .ring svg { display: block; width: 100%; height: 100%; transform: rotate(-90deg); }
  .ring circle { fill: none; stroke-width: 9; }
  .ring-track { stroke: #2E2E31; }
  .ring-bar { stroke-linecap: round; }
  .ring-alert.breathe { animation: pulse-bar 2.4s ease-in-out 2; }
  .intro .ring-bar { animation: ring-grow .5s ease-out both; }
  @keyframes ring-grow { from { stroke-dasharray: 0 100; } }
  .ring-text { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; }
  .ring .use-val { font-size: 30px; }
  .ring .use-val.stale { font-size: 20px; }
  .ring .use-label { font-size: 12px; }
  /* 次要額度（每週）：數字與長條 */
  .use.sub .use-val { font-size: 24px; }
  .use.sub .use-val:not(.full, .stale) { color: #F0EFED; }
  .use.sub .use-foot { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 0 8px; margin-top: 6px; }
  .use.sub .use-reset { font-size: 13px; }
  .more {
    display: flex; align-items: center; justify-content: center; gap: 6px; align-self: center; justify-self: center;
    padding: 6px 14px; border: none; border-radius: 7px; background: none; color: #BDBCB9; font: inherit; font-size: 13px; cursor: pointer;
  }
  .more:hover { background: #29292C; }
  .more.open .chev { transform: rotate(180deg); }
  .stack:not(.open) #usageCard { display: none; }
  .use .bar { margin-top: 4px; height: 7px; border-radius: 4px; }
  .use .fill { border-radius: 4px; }
  .bar { position: relative; background: #2E2E31; border-radius: 3px; height: 5px; }
  .bar.full { background: var(--red); }
  .bar .fill { height: 100%; border-radius: 3px; }
  .bar.breathe { animation: pulse-bar 2.4s ease-in-out 2; }
  .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  .roll { display: inline-block; position: relative; clip-path: inset(0); }
  .roll i { display: inline-block; font-style: normal; animation: roll-in .5s ease-out both; }
  .roll::before { content: attr(data-old); position: absolute; left: 0; top: 0; animation: roll-out .5s ease-out both; }
  @keyframes roll-in { from { transform: translateY(var(--from)); } to { transform: none; } }
  @keyframes roll-out { from { transform: none; } to { transform: translateY(calc(var(--from) * -1)); } }
  @media (prefers-reduced-motion: reduce) {
    .intro .ring-bar, .intro .bar .fill, .breathe { animation: none !important; }
  }
  #usageCard {
    grid-column: 1 / -1; min-width: 0; display: flex; flex-direction: column;
    padding: clamp(10px, 1.6vh, 24px) clamp(12px, 1.5vw, 30px);
    font-size: clamp(12px, 1.8vh, 19px);
    --usage-gap: clamp(6px, calc(2.4vh - 10px), 22px);
    --usage-row-pad: clamp(3px, .7vh, 11px);
  }
  .usage-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 12px; margin-bottom: var(--usage-gap); }
  #usageHeading { display: flex; align-items: center; flex-wrap: wrap; gap: 5px 8px; }
  #usageTitle, #usageDetail h3 { margin: 0; font-size: 1.16em; }
  #usageBody { display: flex; flex-direction: column; flex: 1; min-width: 0; }
  #usageTable { width: 100%; flex: 1; border-collapse: collapse; text-align: left; }
  #usageTable th, #usageTable td { padding: var(--usage-row-pad) clamp(4px, .65vw, 14px); border-bottom: 1px solid #343437; }
  #usageTable thead, .usage-muted { color: #BDBCB9; }
  #usageTable thead th { font-weight: 500; }
  #usageTable tbody th { font-weight: 600; }
  #usageTable .c-tokens, #usageTable .c-cost, #usageTable .c-cpm { text-align: right; white-space: nowrap; }
  #usageTable .c-action { text-align: right; }
  #usageTable .c-trend { width: 28%; }
  @media (min-width: 1100px) {
    #usageTable { table-layout: fixed; }
    #usageTable thead .c-tokens { width: 11%; }
    #usageTable thead .c-cost { width: 10%; }
    #usageTable thead .c-cpm { width: 14%; }
    #usageTable thead th:last-child { width: 8%; }
  }
  #usageTable [data-tool="total"] > * { border-bottom: 0; font-weight: 600; }
  .usage-tool { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 6px; overflow-wrap: anywhere; }
  .usage-tool .dot { align-self: center; margin-right: 0; }
  .plan, .grant-chip { padding: 1px 7px; border-radius: 6px; background: #2E2E31; color: #CFCECB; font-weight: 500; }
  .prov-warning { flex-basis: 100%; color: var(--yellow); font-weight: 400; overflow-wrap: anywhere; }
  .usage-small, .plan, .grant-chip, .prov-warning { font-size: max(11px, .86em); }
  .usage-share { background: #2E2E31; height: 4px; border-radius: 3px; margin: 4px 0 0 auto; width: 100%; }
  .usage-share span { display: block; min-width: 3px; height: 100%; border-radius: inherit; }
  .usage-note { margin: var(--usage-row-pad) 0 0; }
  .usage-trend { display: flex; gap: 8px; align-items: center; color: #BDBCB9; }
  .usage-trend svg { display: block; width: 100%; min-width: 0; height: clamp(24px, 4vh, 48px); }
  .usage-trend span { flex: none; }
  #usageTable .trend-peak { width: 9em; text-align: left; white-space: nowrap; }
  #usageDetail { flex: 1; display: grid; grid-template-columns: 1.35fr 1fr 1.05fr; gap: var(--usage-gap); }
  .usage-column { display: flex; flex-direction: column; gap: var(--usage-gap); min-width: 0; }
  .usage-panel {
    display: flex; flex-direction: column; flex: 1 1 auto; min-width: 0;
    padding: var(--usage-gap); background: #222224; border-radius: 9px; overflow-wrap: anywhere;
  }
  #usageDetail h3 { margin-bottom: var(--usage-row-pad); }
  .usage-panel p { margin: var(--usage-row-pad) 0 0; }
  .usage-panel code { font-family: inherit; white-space: nowrap; }
  .model-table { width: 100%; border-collapse: collapse; text-align: right; }
  .model-table th, .model-table td { padding: min(var(--usage-row-pad), 8px) 3px; border-bottom: 1px solid #343437; }
  .model-table thead th { color: #BDBCB9; font-weight: 500; }
  .model-table tbody th { font-weight: 400; }
  .model-table th:first-child { text-align: left; }
  .model-table td { white-space: nowrap; }
  .usage-lines { list-style: none; margin: 0; padding: 0; }
  .usage-lines li { padding: var(--usage-row-pad) 0; }
  @media (min-width: 1100px) {
    .grant-lines li { padding-block: calc(var(--usage-row-pad) / 2); }
  }
  .usage-pair { display: flex; justify-content: space-between; align-items: baseline; gap: 4px 8px; }
  #usageDetail .usage-trend { flex-direction: column; align-items: stretch; gap: var(--usage-row-pad); }
  #usageDetail .usage-trend svg { height: clamp(44px, calc(16vh - 72px), 160px); }
  .usage-mobile-label { display: none; }
  @media (max-width: 699px) {
    .tab, .detail-btn, .back-btn { min-height: 40px; }
    #usageTable, #usageTable tbody { display: block; }
    #usageTable thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
    #usageTable tr { display: grid; padding: 8px 0; border-bottom: 1px solid #343437; }
    #usageTable th, #usageTable td { border: 0; }
    #usageTable tbody th { padding-bottom: 7px; }
    #usageTable .c-tokens, #usageTable .c-cost, #usageTable .c-cpm {
      display: flex; justify-content: space-between; align-items: baseline; gap: 6px; white-space: normal;
    }
    #usageTable .c-trend, #usageTable [data-tool="total"] .c-action { display: none; }
    #usageTable .c-tokens > div { width: 48%; }
    .usage-mobile-label { display: inline; text-align: left; color: #BDBCB9; }
    #usageDetail { grid-template-columns: minmax(0, 1fr); }
    .model-table { font-size: max(11px, .93em); }
  }
  @media (min-width: 700px) and (max-width: 1099px) {
    #usageTable { font-size: min(14px, 1em); }
    #usageTable .c-trend { display: none; }
    #usageTable .usage-tool > span:not(.prov-warning) { white-space: nowrap; }
    #usageDetail { grid-template-columns: 1.25fr 1fr; }
    #usageDetail > :last-child { grid-column: 1 / -1; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  .footer { font-size: 11px; color: #9B9A97; text-align: center; padding: 2px 0 8px; }
  @media (min-width: 700px) and (max-width: 1099px) {
    #advice { max-width: 900px; }
    .stack { max-width: 900px; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: start; }
    #quota, .more, .footer { grid-column: 1 / -1; }
    #quota { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (min-width: 1100px) {
    /* 以 Windows 150% 縮放的 1920x1080 筆電為基準：瀏覽器 100% 時可用約 1280x560，要一頁放下 */
    body { height: 100vh; display: flex; flex-direction: column; padding: 12px 12px 4px; }
    #snapshotNotice { flex: none; }
    #advice {
      flex: none; max-width: none; margin: 0 0 10px; flex-wrap: nowrap;
      min-height: 36px; height: 40px; padding: 0 14px;
    }
    .advice-pick, .advice-why, .advice-alt { white-space: nowrap; }
    .advice-grant { margin-left: auto; }
    .stack {
      flex: 1; min-height: 0; max-width: none; display: grid; gap: 12px; align-items: stretch;
      grid-template-columns: minmax(0, 1.25fr) repeat(3, minmax(0, 1fr));
      grid-template-rows: 1fr auto auto;
    }
    #quota { grid-column: 1 / -1; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
    .pool { padding: clamp(14px, 3vh, 28px) 22px; }
    .pool-name { font-size: 16px; }
    .use.main { flex: 1; flex-direction: column; justify-content: center; gap: 8px; margin-top: 4px; text-align: center; }
    .ring { width: min(100%, clamp(150px, 34vh, 330px)); height: auto; aspect-ratio: 1; container-type: inline-size; }
    .ring .use-val { font-size: 25cqw; }
    .ring .use-val.stale { font-size: 15cqw; }
    .ring .use-label { font-size: 13px; }
    .use.main .use-reset { font-size: clamp(18px, 3.4vh, 26px); }
    .use.main .use-at { font-size: 13px; }
    .use.sub { margin-top: 8px; }
    .use.sub .use-val { font-size: clamp(24px, 4.6vh, 38px); }
    .use.sub .use-reset { font-size: 14px; }
    .stack:not(.open) { grid-template-rows: 1fr auto auto; row-gap: 6px; }
    .more { grid-column: 1 / -1; }
    .footer { grid-column: 1 / -1; padding: 0; }
    .stack.open { grid-template-columns: repeat(4, minmax(0, 1fr)); grid-template-rows: auto minmax(min-content, 1fr) auto; gap: 10px 12px; }
    .stack.open .pool { padding: clamp(8px, 1.8vh, 18px) 18px; }
    .stack.open .use.main { flex: none; flex-direction: row; justify-content: flex-start; gap: 16px; margin-top: clamp(4px, 1vh, 10px); text-align: left; }
    .stack.open .ring { width: clamp(80px, 15.5vh, 170px); }
    .stack.open .ring .use-label { font-size: max(11px, 8cqw); }
    .stack.open .use.main .use-reset { font-size: clamp(16px, 2.5vh, 22px); }
    .stack.open .use.sub { margin-top: 0; }
    .stack.open .use.sub .use-val { font-size: clamp(20px, 3.4vh, 30px); }
    .stack.open .use.sub .use-foot { margin-top: 3px; }
    .stack.open .more { grid-row: 3; padding: 2px 14px; }
    .stack.open .footer { grid-row: 3; justify-self: end; align-self: center; }
  }
  @media (min-width: 1100px) and (max-width: 1200px) {
    .pool, .stack.open .pool { padding-inline: 14px; }
    .pool-name { font-size: 14px; }
    .pool-badge { font-size: 13px; padding-inline: 5px; }
  }
  @media (min-width: 1100px) and (max-height: 680px) {
    #advice { height: 36px; margin-bottom: 6px; }
    .stack.open { gap: 6px 12px; }
    .stack.open .pool { padding: 6px 14px; }
    .stack.open .ring { width: clamp(68px, 12vh, 130px); }
    .stack.open .use.sub .use-val { font-size: clamp(18px, 3vh, 26px); }
  }
  @media (min-width: 1100px) and (max-height: 760px) {
    #usageCard { --usage-gap: 6px; --usage-row-pad: 3px; padding-block: 8px; }
    #usageDetail .usage-trend svg { height: 44px; }
  }
  @media (min-width: 1100px) and (min-height: 1000px) {
    .stack.open .pool { padding-block: clamp(18px, calc(5vh - 32px), 32px); }
    .stack.open .ring { width: clamp(155px, calc(30vh - 145px), 230px); }
    #usageDetail .usage-panel > .usage-lines:not(.grant-lines) { flex: 1; display: flex; flex-direction: column; justify-content: space-evenly; }
  }
</style>
</head>
<body>
  <div id="snapshotNotice" role="status"></div>
  <div id="advice" role="status"></div>
  <div class="stack">
    <section class="card" id="quota" aria-label="額度使用率與重置時間"></section>
    <button type="button" class="more" id="more"><span>費用與用量明細</span><span class="chev">▾</span></button>
    <section class="card" id="usageCard" aria-labelledby="usageTitle">
      <div class="usage-head">
        <div id="usageHeading"></div>
        <div class="tabs" id="tabs" role="group" aria-label="統計期間"></div>
      </div>
      <div id="usageBody"></div>
    </section>
    <div class="footer" id="footer"></div>
  </div>

<script>
const DATA = __DATA_JSON__;
const store = {
  get(k, d) { try { const v = localStorage.getItem("srd." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem("srd." + k, JSON.stringify(v)); } catch (e) {} },
};
const PERIODS = [["today", "今天"], ["yesterday", "昨天"], ["last30", "近 30 天"]];
const snapshot = new Date(DATA.generated_at.replace(" ", "T"));
if (snapshot.toDateString() !== new Date(Date.now()).toDateString()) {
  const yesterday = new Date(snapshot);
  yesterday.setDate(yesterday.getDate() - 1);
  PERIODS[0][1] = DATA.generated_at.slice(5, 10);
  PERIODS[1][1] = yesterday.toLocaleDateString("sv-SE").slice(5);
}
function isDataStale(now = Date.now()) {
  return now - snapshot > 600000;
}
function renderSnapshotNotice() {
  const served = location.protocol.startsWith("http") && DATA.stamp;
  document.getElementById("snapshotNotice").textContent = isDataStale()
    ? `這是 ${DATA.generated_at.slice(5)} 的資料${served ? "，正在等新資料" : ""}` : "";
}
let period = store.get("period", "today");
if (!PERIODS.some(p => p[0] === period)) period = "today";
const BLUE = "#C6C5C1", YELLOW = "#E0A93F", RED = "#E5625E";

function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]); }
function fmtMoneyExact(n) { return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function fmtTokens(n) {
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(n);
}
function fmtDuration(mins) {
  mins = Math.max(0, Math.round(mins));
  const d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60;
  return (d ? d + " 天 " : "") + (d || h ? h + " 小時 " : "") + m + " 分";
}
function fmtAt(t, roundMinute = false) {
  if (roundMinute) t = Math.round(t / 60000) * 60000;
  return new Date(t).toLocaleString("zh-TW", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
}

// ---------- 收合（記住開關狀態） ----------
function setupCaret(btn, panel, key) {
  const apply = open => { btn.classList.toggle("open", open); btn.setAttribute("aria-expanded", open); panel.classList.toggle("open", open); };
  apply(store.get("open." + key, false));
  btn.onclick = () => { const open = !panel.classList.contains("open"); store.set("open." + key, open); apply(open); };
}

// ---------- 額度條 pace（依 OpenUsage 規則） ----------
// 藍：照目前速度重置時還剩 ≥10%；黃：會落在最後 10% 內但仍有 ≥1% 餘裕；紅：重置前會用完或剛好用完。
// 窗太新（經過 <5%）、尚未開始或沒有重置時間時無從預估，改依用量本身上色：≥80% 黃、≥90% 紅。
function pace(w, now) {
  const u = Math.min(100, Math.max(0, w.pct));
  const reset = w.resets_at ? Date.parse(w.resets_at) : null;
  // 短窗（5 小時）用量 0% 時，閒置的回應可能是：沒有重置時間、重置時間已過、或重置時間＝現在＋整個窗長
  // （Codex/Antigravity 實測是第三種；Claude 閒置時是哪種尚未觀察到，三種都當成尚未開始）
  const shortWin = w.secs && w.secs < 604800;
  const notStarted = w.not_started || (u === 0 && (!reset ||
    (shortWin && (reset <= now || reset - now >= w.secs * 1000 - 120000))));
  const r = { u, color: BLUE, note: "", hover: "", resetAt: "", stale: false };
  if (notStarted) { r.resetText = "尚未開始計時"; r.resetAt = "送出第一則訊息後開始"; }
  else if (!reset) r.resetText = "重置時間未知";
  else if (reset <= now) { r.resetText = "已重置"; r.resetAt = fmtAt(reset, true); r.stale = true; }
  else {
    const remaining = reset - now;
    r.resetText = remaining < 60000 ? "不到 1 分鐘後重置" : `${fmtDuration(remaining / 60000)}後重置`;
    r.resetAt = fmtAt(reset, true);
  }

  if (u >= 99.5) { Object.assign(r, { color: RED, note: "已達上限", hover: "已達上限" }); return r; }
  const L = (w.secs || 0) * 1000;
  const e = reset && L && reset > now ? 1 - (reset - now) / L : null;
  if (notStarted || u === 0 || e === null || e < 0.05) {
    r.color = u >= 90 ? RED : u >= 80 ? YELLOW : BLUE;
    return r;
  }
  const proj = u / e;
  if (proj <= 90) {
    r.hover = `照目前速度，重置時約剩 ${Math.round(100 - proj)}%`;
  } else if (100 - proj >= 1) {
    Object.assign(r, { color: YELLOW, note: `重置時約用到 ${Math.round(proj)}%`,
      hover: `照目前速度，重置時約用掉 ${Math.round(proj)}%` });
  } else {
    const start = reset - L;
    const runout = start + (now - start) * 100 / u;
    Object.assign(r, { color: RED,
      note: runout < reset - 60000 ? `預計 ${fmtDuration((runout - now) / 60000)}後用完` : "預計剛好用完",
      hover: proj > 100.5 ? `照目前速度，重置前會超出上限約 ${Math.round(proj - 100)}%` : "照目前速度，重置時約用掉 100%" });
  }
  return r;
}

const CLOCK_SVG = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="8" cy="8" r="6.2"/><path d="M8 4.6V8l2.4 1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const WARN_SVG = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M8 2.2L14.2 13.2H1.8L8 2.2z" stroke-linejoin="round"/><path d="M8 6.3v3.2" stroke-linecap="round"/><circle cx="8" cy="11.4" r="0.7" fill="currentColor" stroke="none"/></svg>';

function windowState(w, now) {
  const r = pace(w, now);
  const kind = w.secs === 18000 ? "short" : w.secs === 604800 ? "weekly" : (w.secs && w.secs < 604800 ? "short" : "weekly");
  const remaining = 100 - (typeof w.pct === "number" ? w.pct : r.u);
  const reset = w.resets_at ? Date.parse(w.resets_at) : null;
  const msToReset = reset !== null && !Number.isNaN(reset) ? reset - now : null;
  const notStarted = r.resetText === "尚未開始計時";
  const stale = !notStarted && (msToReset === null || msToReset <= 0);
  const capped = !notStarted && !stale && r.u >= 99.5;
  const eligible = !notStarted && !stale && !capped;
  const lengthMs = (w.secs || 0) * 1000;
  const elapsedMs = lengthMs - msToReset;
  const canProject = eligible && lengthMs > 0 && elapsedMs >= lengthMs * 0.05 && r.u > 0;
  const runout = canProject && lengthMs - elapsedMs * 100 / r.u >= 60000;
  const nearlyFullAtReset = canProject && r.u / (elapsedMs / lengthMs) > 99;
  const low = eligible && !runout && (remaining < 10 || nearlyFullAtReset);
  const soonThreshold = kind === "weekly" ? 12 * 3600000 : 30 * 60000;
  const soon = !notStarted && !stale && msToReset !== null && msToReset > 0 && remaining >= 20 && msToReset <= soonThreshold;
  return {
    pace: r, kind, remaining, msToReset,
    stale, capped, runout, low, soon, notStarted,
    yellowNote: r.color === YELLOW && !!r.note,
  };
}

function isShortFastWindow(ws) {
  return ws.kind === "short" && ws.remaining >= 10 && (ws.runout || ws.low);
}

function isShortFast(states) {
  return states.some(ws => ws.kind === "weekly" && ws.soon)
    && states.some(isShortFastWindow)
    && states.every(ws => !ws.stale && !ws.capped
      && (!(ws.runout || ws.low) || isShortFastWindow(ws)));
}

function poolState(pool, now, dataStale) {
  if (dataStale || pool.error || !pool.windows || !pool.windows.length) return "stale";
  const states = pool.windows.map(({ w }) => windowState(w, now));
  if (states.some(ws => ws.stale)) return "stale";
  if (states.some(ws => ws.capped)) return "capped";
  if (isShortFast(states)) return "soon";
  if (states.some(ws => ws.runout)) return "runout";
  if (states.some(ws => ws.low)) return "low";
  if (states.some(ws => ws.soon)) return "soon";
  if (states.every(ws => ws.notStarted)) return "notStarted";
  return "normal";
}

function fmtSoonWhy(ws) {
  const prefix = ws.kind === "weekly" ? "本週" : "5 小時";
  const rem = Math.round(ws.remaining);
  const resetPart = ws.msToReset < 60000 ? "不到 1 分鐘後重置" : `${fmtDuration(ws.msToReset / 60000)}後重置`;
  return `${prefix}剩 ${rem}%，${resetPart}`;
}

function pickAdvice(pools, now, dataStale) {
  if (dataStale) return { status: "stale", pick: null, alt: null, why: "" };
  const analyzed = pools.map((pool, idx) => {
    const state = poolState(pool, now, dataStale);
    const wins = (pool.windows || []).map(({ w, label }) => ({ w, label, ws: windowState(w, now) }));
    const weeklySoon = wins.find(x => x.ws.soon && x.ws.kind === "weekly");
    const shortSoon = wins.find(x => x.ws.soon && x.ws.kind === "short");
    const chosenSoon = weeklySoon || shortSoon || null;
    const weeklyWin = wins.find(x => x.ws.kind === "weekly" && !x.ws.notStarted && x.ws.msToReset !== null && x.ws.msToReset > 0);
    return {
      pool, idx, state, wins, chosenSoon,
      soonPriority: weeklySoon ? (isShortFast(wins.map(x => x.ws)) ? 1 : 0) : 2,
      hasYellow: wins.some(x => x.ws.yellowNote),
      weeklyMs: weeklyWin ? weeklyWin.ws.msToReset : Infinity,
    };
  });

  const soonList = analyzed.filter(a => a.state === "soon" && a.chosenSoon).sort((a, b) => {
    if (a.soonPriority !== b.soonPriority) return a.soonPriority - b.soonPriority;
    if (a.chosenSoon.ws.msToReset !== b.chosenSoon.ws.msToReset) return a.chosenSoon.ws.msToReset - b.chosenSoon.ws.msToReset;
    if (a.chosenSoon.ws.remaining !== b.chosenSoon.ws.remaining) return b.chosenSoon.ws.remaining - a.chosenSoon.ws.remaining;
    return a.idx - b.idx;
  });

  const normalList = analyzed.filter(a => a.state === "notStarted" || a.state === "normal").sort((a, b) => {
    if (a.hasYellow !== b.hasYellow) return a.hasYellow ? 1 : -1;
    if (a.weeklyMs !== b.weeklyMs) return a.weeklyMs - b.weeklyMs;
    return a.idx - b.idx;
  });

  if (soonList.length) {
    const pick = soonList[0];
    const alt = soonList[1] || normalList[0] || null;
    return { status: "soon", pick: pick.pool, alt: alt ? alt.pool : null, why: fmtSoonWhy(pick.chosenSoon.ws) };
  }
  if (normalList.length) {
    const pick = normalList[0];
    const alt = normalList[1] || null;
    return { status: "available", pick: pick.pool, alt: alt ? alt.pool : null, why: "目前沒有快重置的額度" };
  }
  return { status: "none", pick: null, alt: null, why: "" };
}

function pickExpiringGrant(providers, now) {
  const candidates = [];
  providers.forEach(p => {
    const items = p.quota && p.quota.grants && p.quota.grants.items;
    if (!Array.isArray(items)) return;
    const shortName = p.name.replace(/ (Code|CLI)$/, "");
    items.forEach(it => {
      if (!it || !it.ends_at) return;
      const exp = Date.parse(it.ends_at);
      if (Number.isNaN(exp)) return;
      const ms = exp - now;
      if (ms > 0 && ms <= 48 * 3600000) {
        candidates.push({ shortName, exp, ms, left: it.left || 1 });
      }
    });
  });
  if (!candidates.length) return "";
  candidates.sort((a, b) => a.exp - b.exp);
  const first = candidates[0];
  const sameCount = candidates.filter(c => c.exp === first.exp && c.shortName === first.shortName)
    .reduce((sum, c) => sum + c.left, 0);
  const dur = first.ms < 60000 ? "不到 1 分鐘" : fmtDuration(first.ms / 60000);
  const countTxt = sameCount > 1 ? ` ${sameCount} 張` : "";
  return `${first.shortName} 重置券 ${dur}後到期（${fmtAt(first.exp, true)}）${countTxt}`;
}

// ---------- 額度：每個額度池一欄，各列 5 小時與每週 ----------
function quotaPools(providers) {
  const AGY_FIXED = ["Antigravity Gemini", "Antigravity Claude/GPT"];
  return providers.flatMap(p => {
    const q = p.quota, base = { color: p.color, note: "", error: "", windows: [] };
    if (!q || q.error || !q.windows || !q.windows.length) {
      const err = (q && q.error) || "讀不到額度";
      if (p.name === "Antigravity CLI") return AGY_FIXED.map(name => ({ ...base, name, error: err }));
      return [{ ...base, name: p.name, error: err }];
    }
    const groups = new Map();
    q.windows.forEach(w => {
      const m = (w.label || "").match(/^(.*?)\s*(5 小時|每週)$/);
      const name = m && m[1] ? `${p.name.replace(/ CLI$/, "")} ${m[1]}` : p.name;
      if (!groups.has(name)) groups.set(name, { ...base, name, note: q.note || "", windows: [] });
      groups.get(name).windows.push({ w, label: m ? m[2] : w.label });
    });
    if (p.name === "Antigravity CLI") {
      return AGY_FIXED.map(name => groups.get(name) || { ...base, name, error: "讀不到額度" });
    }
    return [...groups.values()];
  });
}

function useHtml(pool, { w, label }, now, i, poolIsStale, shortFast) {
  const ws = windowState(w, now), r = ws.pace, full = r.u >= 99.5 && !r.stale, key = esc(`${pool.name}/${label}`);
  const alert = full ? ` data-alert="${key}"` : "", used = r.stale ? 0 : r.u;
  const paceColor = shortFast && isShortFastWindow(ws) ? YELLOW : r.color;
  const color = paceColor === BLUE ? pool.color : paceColor;  // 正常用各家識別色，警示才變黃／紅
  const val = `<div class="use-val${full ? " full" : ""}${r.stale ? " stale" : ""}" data-num="${key}"${alert}>${r.stale ? "待更新" : Math.round(r.u) + "%"}</div>`;
  const showSoon = !poolIsStale && ws.soon && !r.note;
  let warnInner = "";
  let warnCls = "use-warn";
  let warnStyle = `color:${paceColor}`;
  if (!r.stale && r.note) {
    warnInner = `${WARN_SVG}<span>${esc(r.note)}</span>`;
  } else if (showSoon) {
    warnInner = `${CLOCK_SVG}<span>快重置 · 剩 ${Math.round(ws.remaining)}%</span>`;
    warnCls += " soon";
    warnStyle = "";
  }
  const warn = `<div class="${warnCls}"${warnStyle ? ` style="${warnStyle}"` : ""}>${warnInner}</div>`;
  const reset = `<div class="use-reset${showSoon ? " soon-reset" : ""}">${esc(r.resetText)}</div>`, at = `<div class="use-at">${esc(r.resetAt) || "&nbsp;"}</div>`;
  if (i === 0) return `<div class="use main" title="${esc(r.hover)}">
    <div class="ring">
      <svg viewBox="0 0 120 120" aria-hidden="true"><circle class="ring-track" cx="60" cy="60" r="54"></circle>${
        used > 0 ? `<g class="ring-alert"${alert}><circle class="ring-bar" cx="60" cy="60" r="54" pathLength="100" stroke="${color}" stroke-dasharray="${used} 100"></circle></g>` : ""}</svg>
      <div class="ring-text">${val}<div class="use-label">${esc(label)}已用</div></div>
    </div>
    <div>${warn}${reset}${at}</div>
  </div>`;
  return `<div class="use sub" title="${esc(r.hover)}">
    ${warn}
    <div class="use-label"><span>${esc(label)}已用</span>${val}</div>
    <div class="bar"${alert}><div class="fill" style="width:${used}%;background:${color}"></div></div>
    <div class="use-foot">${reset}${at}</div>
  </div>`;
}

function poolBadgeHtml(state, isPick) {
  if (isPick) return '<span class="pool-badge pick">先用</span>';
  if (state === "soon") return '<span class="pool-badge soon">快重置</span>';
  if (state === "runout" || state === "low") return '<span class="pool-badge warn">省著用</span>';
  if (state === "capped") return '<span class="pool-badge danger">已達上限</span>';
  if (state === "stale") return '<span class="pool-badge stale">待更新</span>';
  return "";
}

function renderAdvice(advice, grantText) {
  const el = document.getElementById("advice");
  if (!el) return;
  let html = "";
  if (advice.status === "stale") {
    html = `<span class="advice-pick">資料過期，更新後再給建議</span>`;
  } else if (advice.status === "soon") {
    html = `<span class="advice-pick">先用 ${esc(advice.pick.name)}</span><span class="advice-why">${esc(advice.why)}</span>` +
      (advice.alt ? `<span class="advice-alt">備選 ${esc(advice.alt.name)}</span>` : "");
  } else if (advice.status === "available") {
    html = `<span class="advice-pick">可用 ${esc(advice.pick.name)}</span><span class="advice-why">${esc(advice.why)}</span>` +
      (advice.alt ? `<span class="advice-alt">備選 ${esc(advice.alt.name)}</span>` : "");
  } else {
    html = `<span class="advice-pick">目前沒有建議先用的額度</span>`;
  }
  if (grantText) html += `<span class="advice-grant">${esc(grantText)}</span>`;
  if (el.dataset.lastHtml !== html) {
    el.dataset.lastHtml = html;
    el.innerHTML = html;
  }
}

function renderQuota() {
  const now = Date.now();
  const dataStale = isDataStale(now);
  const pools = quotaPools(DATA.providers);
  const advice = pickAdvice(pools, now, dataStale);
  const grantText = pickExpiringGrant(DATA.providers, now);
  renderAdvice(advice, grantText);
  const pickName = advice.status === "soon" && advice.pick ? advice.pick.name : null;
  document.getElementById("quota").innerHTML = pools.map(pool => {
    const state = poolState(pool, now, dataStale);
    const shortFast = state === "soon" && isShortFast(pool.windows.map(({ w }) => windowState(w, now)));
    const isPick = pickName !== null && pool.name === pickName;
    const badge = poolBadgeHtml(state, isPick);
    return `<div class="pool${isPick ? " pick" : ""}" style="--c:${pool.color}">
      <div class="pool-name"><span class="dot" style="background:${pool.color}"></span>${esc(pool.name)}${badge}</div>
      ${pool.note ? `<div class="pool-note">${esc(pool.note)}</div>` : ""}
      ${pool.error ? `<div class="pool-error">${esc(pool.error)}</div>` : pool.windows.map((x, i) => useHtml(pool, x, now, i, state === "stale", shortFast)).join("")}
    </div>`;
  }).join("");
}

// ---------- 依工具統計 ----------
const usageHeading = document.getElementById("usageHeading");
const usageBody = document.getElementById("usageBody");
const tabsEl = document.getElementById("tabs");
const fullTokens = n => n.toLocaleString("en-US") + " tokens";
const fullMoney = n => "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 12 });
const isAntigravity = p => p.name === "Antigravity CLI";
const toolName = p => isAntigravity(p) ? "Antigravity" : p.name;
let detailProvider;

function setupUsage() {
  const saved = session.get("usageTool");
  detailProvider = DATA.providers.find(p => p.name === saved);
  PERIODS.forEach(([key, label]) => {
    const tab = document.createElement("button");
    tab.type = "button";
    tab.className = "tab";
    tab.textContent = label;
    tab.dataset.key = key;
    tab.onclick = () => {
      if (period === key) return;
      period = key;
      store.set("period", period);
      renderUsage();
      saveNums();
    };
    tabsEl.appendChild(tab);
  });
  usageBody.onclick = event => {
    const button = event.target.closest(".detail-btn");
    if (!button) return;
    detailProvider = DATA.providers.find(p => p.name === button.closest("tr").dataset.tool);
    session.set("usageTool", detailProvider.name);
    renderUsage();
    usageHeading.querySelector(".back-btn").focus();
  };
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && detailProvider && document.querySelector(".stack.open")) {
      event.preventDefault();
      closeUsageDetail();
    }
  });
  renderUsage();
}

function closeUsageDetail() {
  const name = detailProvider.name;
  detailProvider = undefined;
  session.set("usageTool", null);
  renderUsage();
  [...usageBody.querySelectorAll(".detail-btn")].find(btn => btn.closest("tr").dataset.tool === name)?.focus();
  saveNums();
}

function renderUsage() {
  for (const tab of tabsEl.children) {
    const active = tab.dataset.key === period;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-pressed", active);
  }
  usageHeading.innerHTML = detailProvider
    ? `<button type="button" class="back-btn">← 回總覽</button><h2 id="usageTitle">${esc(toolName(detailProvider))}</h2>${toolLabelsHtml(detailProvider)}`
    : `<h2 id="usageTitle">依工具統計</h2>
      <span class="info" tabindex="0" title="花費是用本機紀錄的 token 數乘上官方 API 單價估算，不是官方帳單（Claude 由 splitrail 計算，Codex／Antigravity 由本儀表板自行計算）。Tokens 含 input、output 與 cached。">ⓘ</span>`;
  if (detailProvider) usageHeading.querySelector(".back-btn").onclick = closeUsageDetail;
  usageBody.innerHTML = detailProvider ? detailHtml(detailProvider) : usageTableHtml();
}

function grantChipHtml(p) {
  const g = p.quota?.grants;
  if (!g?.count) return "";
  const items = g.items || [];
  const available = items.reduce((sum, item) => sum + (item.usable_now ? item.left : 0), 0);
  const suffix = items.some(item => item.left > 0 && !item.usable_now) ? `（${available} 張可用）` : "";
  return `<span class="grant-chip">${esc(`重置券 ${g.count} 張${suffix}`)}</span>`;
}

function toolLabelsHtml(p) {
  return `${isAntigravity(p) ? '<span class="usage-small usage-muted">兩池合計</span>' : ""}
    ${p.quota?.plan ? `<span class="plan">${esc(p.quota.plan)}</span>` : ""}`;
}

function toolCellHtml(p) {
  return `<div class="usage-tool"><span class="dot" style="background:${esc(p.color)}"></span>
    <span>${esc(toolName(p))}</span>${toolLabelsHtml(p)}
    ${grantChipHtml(p)}${p.warning ? `<span class="prov-warning">${esc(p.warning)}</span>` : ""}</div>`;
}

function spendCellsHtml(s, totalTokens, p) {
  const unpriced = s.unpriced_tokens || 0;
  const priced = s.tokens - unpriced;
  const cpm = priced > 0 ? s.cost / priced * 1e6 : 0;
  const status = !s.tokens ? "無資料" : !priced ? "未計價" : "";
  const cost = status || fmtMoneyExact(s.cost) + (unpriced ? "＋" : "");
  const costTitle = !s.tokens ? "無資料（$0.00）" : priced
    ? fullMoney(s.cost) + (unpriced ? `，另有 ${fullTokens(unpriced)} 未計價` : "")
    : `未計價（${fullTokens(unpriced)}）`;
  const share = p && s.tokens > 0
    ? `<div class="usage-share" aria-hidden="true"><span style="width:${esc(s.tokens / totalTokens * 100)}%;background:${esc(p.color)}"></span></div>` : "";
  const number = (key, value) => p ? esc(value) : `<span data-num="${esc(`total:${period}/${key}`)}">${esc(value)}</span>`;
  return `<td class="c-tokens" title="${esc(fullTokens(s.tokens))}"><span class="usage-mobile-label" aria-hidden="true">用量</span>
      <div>${number("tokens", s.tokens ? fmtTokens(s.tokens) : "無資料")}${share}</div></td>
    <td class="c-cost" title="${esc(costTitle)}"><span class="usage-mobile-label" aria-hidden="true">估計費用</span>${number("cost", cost)}</td>
    <td class="c-cpm" title="${esc(status || fullMoney(cpm) + " / 百萬 tokens")}"><span class="usage-mobile-label" aria-hidden="true">每百萬 token 費用</span>${number("cpm", status || fmtMoneyExact(cpm))}</td>`;
}

function usageTableHtml() {
  const total = { tokens: 0, cost: 0, unpriced_tokens: 0 };
  for (const p of DATA.providers) {
    const s = p.spend[period];
    const unpriced = s.unpriced_tokens || 0;
    total.tokens += s.tokens;
    total.unpriced_tokens += unpriced;
    if (s.tokens > unpriced) total.cost += s.cost;
  }
  const rows = DATA.providers.map(p => `<tr data-tool="${esc(p.name)}">
    <th scope="row">${toolCellHtml(p)}</th>${spendCellsHtml(p.spend[period], total.tokens, p)}
    <td class="c-trend">${trendHtml(p)}</td>
    <td class="c-action"><button type="button" class="detail-btn" aria-label="${esc(`查看詳情：${toolName(p)}`)}">查看詳情</button></td></tr>`).join("");
  return `<table id="usageTable" role="table" aria-labelledby="usageTitle">
    <thead><tr><th scope="col">工具</th><th scope="col" class="c-tokens">用量</th><th scope="col" class="c-cost">估計費用</th>
    <th scope="col" class="c-cpm">每百萬 token 費用</th><th scope="col" class="c-trend">近 30 天趨勢</th><th scope="col"><span class="sr">詳情</span></th></tr></thead>
    <tbody>${rows}<tr data-tool="total"><th scope="row">合計</th>${spendCellsHtml(total, total.tokens)}
      <td class="c-trend"></td><td class="c-action"></td></tr></tbody></table>
    ${total.unpriced_tokens ? `<p class="usage-note usage-small usage-muted">${esc(`＋ 表示另有 ${fullTokens(total.unpriced_tokens)} 的模型沒有單價，未計入金額`)}</p>` : ""}`;
}

function trendHtml(p, detail = false) {
  const days = p.trend;
  const peak = days.reduce((max, day) => day.tokens > max.tokens ? day : max, { tokens: 0 });
  const range = detail && days.length ? `<span>${esc(`${days[0].date} ～ ${days.at(-1).date}`)}</span>` : "";
  if (!peak.tokens) return `<div class="usage-trend usage-small">${range}<span>近 30 天沒有用量</span></div>`;
  const bars = days.map((day, i) => {
    const height = day.tokens ? Math.max(1.2, day.tokens / peak.tokens * 48) : .4;
    return `<rect x="${esc(i)}" y="${esc(48 - height)}" width=".72" height="${esc(height)}"
      fill="${esc(p.color)}" opacity="${esc(day.tokens ? .9 : .3)}"><title>${esc(`${day.date}　${fullTokens(day.tokens)}`)}</title></rect>`;
  }).join("");
  const label = `峰值 ${detail ? peak.date + " · " : ""}${fmtTokens(peak.tokens)}${detail ? " tokens" : ""}`;
  return `<div class="usage-trend usage-small">${range}
    <svg viewBox="0 0 ${esc(days.length)} 48" preserveAspectRatio="none" role="img"
      aria-label="${esc(`近 30 天用量，${peak.date} 峰值 ${fullTokens(peak.tokens)}`)}">${bars}</svg>
    <span class="trend-peak">${esc(label)}</span></div>`;
}

function modelsHtml(s) {
  const byCost = s.cost > 0;
  const total = byCost ? s.cost : s.tokens;
  const unpriced = s.models.filter(m => m.unpriced);
  const priced = s.models.filter(m => !m.unpriced && m.tokens > 0);
  if (!priced.length && !unpriced.length) return '<p class="usage-muted">無資料</p>';
  const shown = [], other = { name: "其他", raw_cost: 0, tokens: 0 };
  const shareLabel = amount => {
    const percent = total > 0 ? amount / total * 100 : 0;
    const rounded = percent.toFixed(0);
    return percent > 0 && rounded === "0" ? "<1%" : rounded + "%";
  };
  priced.forEach((m, i) => {
    if (i < 4) shown.push(m);
    else { other.raw_cost += m.raw_cost; other.tokens += m.tokens; }
  });
  if (other.tokens) shown.push(other);
  const rows = shown.map(m => `<tr><th scope="row">${esc(m.name)}</th><td>${esc(fmtMoneyExact(m.raw_cost))}</td>
    <td title="${esc(byCost ? "費用佔比" : "用量佔比")}">${esc(shareLabel(byCost ? m.raw_cost : m.tokens))}</td>
    <td title="${esc(fullTokens(m.tokens))}">${esc(fmtTokens(m.tokens))}</td></tr>`).join("");
  const unknownTokens = unpriced.reduce((sum, m) => sum + m.tokens, 0);
  const unknown = unpriced.length ? `<tr><th scope="row" title="${esc(unpriced.map(m => m.name).join("、"))}">${esc(`未計價（${unpriced.length} 個模型）`)}</th>
    <td>未計價</td><td>${esc(byCost ? "—" : shareLabel(unknownTokens))}</td>
    <td title="${esc(fullTokens(unknownTokens))}">${esc(fmtTokens(unknownTokens))}</td></tr>` : "";
  return `<table class="model-table"><thead><tr><th scope="col">模型</th><th scope="col">費用</th>
    <th scope="col">佔比</th><th scope="col">tokens</th></tr></thead><tbody>${rows}${unknown}</tbody></table>`;
}

function grantsHtml(p) {
  const g = p.quota?.grants;
  const hint = g?.count > 0 && p.name.includes("Claude") ? '<p class="usage-small usage-muted">在 Claude Code 執行 <code>/rate-limit-options</code> 使用</p>' : "";
  let content;
  if (!g) content = '<p class="usage-muted">未提供</p>';
  else if (!g.count) content = '<p class="usage-muted">目前沒有</p>';
  else if (!g.items?.length) content = `<p class="usage-muted">${esc(`有 ${g.count} 張，期限未提供`)}</p>`;
  else {
    const expires = item => item.ends_at ? new Date(item.ends_at).getTime() : Infinity;
    const items = g.items.filter(item => item.left > 0).sort((a, b) => expires(a) - expires(b));
    const rows = items.slice(0, 4).map(item => `<li>
      <div class="usage-pair"><span>${esc(item.label + (item.left > 1 ? ` ×${item.left}` : ""))}</span><span>${esc(item.usable_now ? "現在可用" : "現在不可用")}</span></div>
      <div class="usage-small usage-muted">${esc(item.ends_at ? "期限 " + fmtAt(item.ends_at) : "無期限")}</div></li>`);
    const remaining = items.slice(4).reduce((sum, item) => sum + item.left, 0);
    content = `<ul class="usage-lines grant-lines">${rows.join("")}</ul>
      ${remaining ? `<p class="usage-small usage-muted">${esc(`另有 ${remaining} 張`)}</p>` : ""}`;
  }
  return `<section class="usage-panel"><h3>額度重置券</h3>${content}${hint}</section>`;
}

function breakdownHtml(p) {
  const rows = p.quota?.breakdown;
  if (!rows) return "";
  const used = rows.filter(r => r.pct > 0).sort((a, b) => b.pct - a.pct);
  const summary = used.map(r => `${r.name} 占 ${Math.round(r.pct)}%`).join("、");
  return `<section class="usage-panel"><h3>每週用途</h3><p>${esc(summary ? `本週已用額度中，${summary}` : "本週沒有用量")}</p></section>`;
}

function detailHtml(p) {
  const s = p.spend[period];
  const parts = [["輸入", s.in], ["輸出", s.out], ["快取（重複使用的輸入）", s.cached]];
  return `<div id="usageDetail" data-tool="${esc(p.name)}">
    <section class="usage-panel"><h3>分模型</h3>${modelsHtml(s)}</section>
    <div class="usage-column">${grantsHtml(p)}${breakdownHtml(p)}</div>
    <div class="usage-column">
      <section class="usage-panel"><h3>用量組成</h3><ul class="usage-lines">
        ${parts.map(([label, n]) => `<li class="usage-pair"><span>${esc(label)}</span><span title="${esc(fullTokens(n))}">${esc(fmtTokens(n))}</span></li>`).join("")}
      </ul></section>
      <section class="usage-panel"><h3>近 30 天趨勢</h3>${trendHtml(p, true)}</section>
    </div></div>`;
}
// ---------- 動畫：警示呼吸、數字滾動（記在 sessionStorage，自動重新載入後接得上；存取失敗就不做動畫） ----------
const session = {
  get(k) { try { return JSON.parse(sessionStorage.getItem("splitrail_" + k)); } catch (e) { return undefined; } },
  set(k, v) { try { sessionStorage.setItem("splitrail_" + k, JSON.stringify(v)); return true; } catch (e) { return false; } },
};
const CALM = matchMedia("(prefers-reduced-motion: reduce)").matches;
const knownAlerts = new Set(session.get("alerts") || []);  // 已經提醒過、還沒解除的警示
const alertStart = new Map();  // 本次載入才出現的警示 → 開始呼吸的時間
function breatheAlerts() {
  const els = [...document.querySelectorAll("[data-alert]")], keys = new Set(els.map(el => el.dataset.alert));
  const now = document.timeline.currentTime || 0;
  knownAlerts.forEach(k => { if (!keys.has(k)) { knownAlerts.delete(k); alertStart.delete(k); } });
  keys.forEach(k => { if (!knownAlerts.has(k)) { knownAlerts.add(k); alertStart.set(k, now); } });
  if (!session.set("alerts", [...knownAlerts])) return;
  els.forEach(el => {
    const start = alertStart.get(el.dataset.alert);
    if (start === undefined || now - start >= 4800) return;
    el.classList.add("breathe");
    el.getAnimations().forEach(a => { a.startTime = start; });  // 每 30 秒重畫時相位接得上
  });
}

const lastNums = session.get("nums") || {};
const numEls = () => [...document.querySelectorAll("[data-num]")];
function saveNums() {
  const nums = session.get("nums") || {};
  numEls().forEach(el => { nums[el.dataset.num] = el.textContent; });
  session.set("nums", nums);
}
function rollNum(el, was) {
  const text = el.textContent, up = parseFloat(text.replace(/[^\d.]/g, "")) >= parseFloat(was.replace(/[^\d.]/g, ""));
  const old = was.padStart(text.length).slice(-text.length);
  el.innerHTML = `<span class="sr">${esc(text)}</span><span aria-hidden="true">${[...text].map((ch, i) =>
    /\d/.test(ch) && ch !== old[i] ? `<span class="roll" data-old="${/\d/.test(old[i]) ? old[i] : ""}" style="--from:${up ? "100%" : "-100%"}"><i>${ch}</i></span>` : esc(ch)).join("")}</span>`;
  setTimeout(() => { if (el.querySelector(".roll")) el.textContent = text; }, 550);
}
function rollChangedNums() {
  const changed = numEls().map(el => [el, lastNums[el.dataset.num]])
    .filter(([el, was]) => was && was !== el.textContent && /\d/.test(was) && /\d/.test(el.textContent));
  saveNums();
  if (!CALM) changed.forEach(([el, was]) => rollNum(el, was));
}

function refreshQuota() {
  renderQuota();
  breatheAlerts();
}

setupCaret(document.getElementById("more"), document.querySelector(".stack"), "details");
setupUsage();
renderSnapshotNotice();
refreshQuota();
rollChangedNums();
if (!session.get("intro") && session.set("intro", 1)) {  // 開場只在這個分頁第一次打開時播
  const root = document.documentElement, done = () => root.classList.remove("intro");
  root.classList.add("intro");
  setTimeout(done, 2000);
  Promise.allSettled(document.getAnimations().filter(a => /-(reveal|grow)$/.test(a.animationName || "")).map(a => a.finished)).then(done);
}
setInterval(() => { refreshQuota(); renderSnapshotNotice(); saveNums(); }, 30000);  // 整頁每 5 分鐘重新載入新資料
document.getElementById("footer").textContent = "資料更新於 " + DATA.generated_at + " · 每 5 分鐘自動重新整理";

// --serve 模式：每次載入頁面（含每 5 分鐘自動重新載入、手動按重新整理）都請伺服器在背景重抓資料，
// 抓完自動換上新資料（重抓約需 20 秒，期間先顯示舊資料）。直接開 html 檔時不做任何事。
if (location.protocol.startsWith("http") && DATA.stamp) {
  const footer = document.getElementById("footer");
  const base = footer.textContent;
  const poll = () => fetch("status").then(r => r.json()).then(s => {
    if (s.stamp !== DATA.stamp) return location.reload();
    footer.textContent = base + (s.refreshing ? " · 正在更新資料…" : s.error ? " · 更新失敗：" + s.error : "");
    if (s.refreshing) setTimeout(poll, 2000);
  }).catch(() => { footer.textContent = base + " · 連不到本機伺服器，資料不會再更新"; });
  fetch("refresh", { method: "POST" }).then(poll, poll);
}
</script>
</body>
</html>
"""


def build_html(providers, generated_at, stamp=None):
    payload = {"generated_at": generated_at, "providers": providers, "stamp": stamp,
               "script": repr(_file_sig(os.path.abspath(__file__)))}
    return HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"))


LOOP_SECONDS = 300  # --loop 的更新間隔，與網頁的自動重新載入間隔一致


def generate(want_html, out_path, open_browser, stamp=None):
    codex_failures = []
    # 各步驟互不相依，同時跑：splitrail 是外部程式、額度查詢是網路請求，等待時不佔 Python
    with concurrent.futures.ThreadPoolExecutor() as pool:
        splitrail_job = pool.submit(run_splitrail)
        antigravity_job = pool.submit(scan_antigravity_daily)
        codex_job = pool.submit(scan_codex_daily, failures=codex_failures)
        quota_jobs = {name: pool.submit(f) for name, f in QUOTA_FETCHERS.items()} if want_html else {}
        data = splitrail_job.result()  # splitrail 失敗時的 sys.exit 會在這裡重新拋出，行為同以前
        fill_claude_costs(data)
        replace_analyzer_daily(data, "Antigravity CLI", *antigravity_job.result())
        codex_daily = codex_job.result()
        quotas = {name: job.result() for name, job in quota_jobs.items()}
    now = datetime.datetime.now()
    today = now.date()
    warning = codex_read_warning(codex_failures, today)
    replace_analyzer_daily(data, "Codex CLI", *codex_daily, warning=warning)
    rows = summarize(data, today)
    print_table(rows, today)
    if warning and not want_html:
        print(warning)

    if want_html:
        providers = build_providers(data, today, quotas)
        html = build_html(providers, now.strftime("%Y-%m-%d %H:%M"), stamp)
        path = out_path or os.path.join(SCRIPT_DIR, "splitrail-dashboard.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"\n已產生視覺化頁面：{path}")
        if open_browser:
            webbrowser.open("file:///" + path.replace("\\", "/"))
        return html


SERVE_PORT = 8765
REFRESH_MIN_SECONDS = 30  # 上次更新完不到 30 秒就不重抓，避免連按重新整理狂打官方額度 API


def load_saved_page(path):
    """讀上次存檔的網頁，取出資料用目前的版面重新產生；沒有存檔或讀不懂就回傳 None。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        data, _ = json.JSONDecoder().raw_decode(text.split("const DATA = ", 1)[1])
        if data["script"] != repr(_file_sig(os.path.abspath(__file__))) or not isinstance(data["providers"], list):
            return None
        return build_html(data["providers"], data["generated_at"], "saved")
    except (OSError, ValueError, LookupError, TypeError):
        return None


def serve(out_path, port):
    """本機網頁伺服器：網頁每次載入都會 POST /refresh，這裡在背景重新產生資料，網頁輪詢 /status 等新資料。"""
    import http.server
    import threading

    state = {"html": None, "stamp": None, "done_at": 0.0, "refreshing": False, "error": None}
    lock = threading.Lock()
    first_ready = threading.Event()
    # 完整抓一次約 10 秒：先給上次的資料，背景抓完網頁會自動換新
    saved = load_saved_page(out_path or os.path.join(SCRIPT_DIR, "splitrail-dashboard.html"))
    if saved:
        state.update(html=saved.encode("utf-8"), stamp="saved")
        first_ready.set()

    def worker():
        try:
            stamp = str(time.time_ns())
            html = generate(True, out_path, False, stamp)
            with lock:
                state.update(html=html.encode("utf-8"), stamp=stamp, error=None)
        except (Exception, SystemExit) as e:  # 單次失敗不讓伺服器掛掉，錯誤顯示在網頁頁尾
            print(f"本次更新失敗：{e!r}", file=sys.stderr)
            with lock:
                state["error"] = str(e) or repr(e)
        finally:
            with lock:
                state.update(refreshing=False, done_at=time.time())
            first_ready.set()

    def start_refresh():
        with lock:
            if state["refreshing"] or time.time() - state["done_at"] < REFRESH_MIN_SECONDS:
                return
            state["refreshing"] = True
        threading.Thread(target=worker, daemon=True).start()

    class Handler(http.server.BaseHTTPRequestHandler):
        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                first_ready.wait()
                with lock:
                    html = state["html"]
                if html is None:
                    self.send(500, f"第一次產生資料就失敗：{state['error']}".encode("utf-8"), "text/plain; charset=utf-8")
                else:
                    self.send(200, html, "text/html; charset=utf-8")
            elif self.path == "/status":
                with lock:
                    body = {k: state[k] for k in ("stamp", "refreshing", "error")}
                self.send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json")
            else:
                self.send(404, b"not found", "text/plain")

        def do_POST(self):
            if self.path != "/refresh":
                return self.send(404, b"not found", "text/plain")
            start_refresh()
            self.send(204, b"", "text/plain")

        def log_message(self, *args):  # 不印每一筆請求，避免洗掉用量表格
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)  # 只聽本機，區網連不進來
    url = f"http://127.0.0.1:{port}/"
    print(f"儀表板伺服器啟動：{url}（關閉這個視窗即停止）")
    start_refresh()
    if "--no-open" not in sys.argv:
        webbrowser.open(url)
    server.serve_forever()


def main():
    # 預設：印表格＋產生網頁並開啟；--text 只印表格；--no-open 不開瀏覽器；
    # --loop 每 5 分鐘在背景重新產生網頁；--html <路徑> 指定網頁輸出位置；
    # --serve 開本機網頁伺服器，網頁定時或按重新整理時即時重抓資料（--port <埠號> 改埠，預設 8765）
    # （.bat 不加參數時自動帶 --serve；--once 只是讓 .bat 走這裡的預設行為，本身不做任何事）
    want_html = "--text" not in sys.argv
    out_path = None
    port = SERVE_PORT
    for i, arg in enumerate(sys.argv):
        if arg == "--html" and i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("-"):
            out_path = sys.argv[i + 1]
        if arg == "--port" and i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit():
            port = int(sys.argv[i + 1])

    if "--serve" in sys.argv:
        serve(out_path, port)
        return

    if "--loop" not in sys.argv:
        generate(want_html, out_path, "--no-open" not in sys.argv)
        return
    while True:
        try:
            generate(True, out_path, False)
        except (Exception, SystemExit) as e:  # 單次失敗（例如 splitrail 暫時出錯）不中斷迴圈
            print(f"本次更新失敗：{e!r}", file=sys.stderr)
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
