"""how-i-work: profile how you work, from your own Claude Code session logs.

Usage:
  python3 profile.py [--days 30] [--out how-i-work.html] [--json how-i-work.json] [--share share.json] [--tsv prompts.tsv]
  python3 profile.py --year 2026 [--out how-i-work-2026.html]   # year in review from monthly snapshots
  python3 profile.py --self-test

Reads ~/.claude/projects/*/*.jsonl locally (the script sends nothing), counts
when, where, what and how you work, and writes an HTML page with the numbers and
charts. Claude writes the findings as JSON and the script lays them out in a fixed
template (--from how-i-work.json --findings findings.json): one TL;DR sentence,
3 improvement cards and 1 card to keep (2 + 1 for --year).
--tsv writes one row per prompt (project, session, local time, first 160 chars)
so patterns can be searched with grep/awk instead of reading transcripts.
--share writes numbers only (no repo, skill, server or agent names, no prompt
text) for collecting into a team dashboard; schema "how-i-work/2".
Every 30-day run also saves that file as ~/.claude/how-i-work/YYYY-MM.json
(the month most of the window falls in); --year joins them into one page.
"""
import collections
import datetime as dt
import html
import json
import math
import os
import re
import statistics
import sys

VERSION = "v0.2"   # axis definitions and cutoffs; frozen until a pilot with several people
BASE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
ROOT = os.path.join(BASE, "projects")
SNAPS = os.path.join(BASE, "how-i-work")     # one numbers-only JSON per month, for the year in review
SKIP_PREFIX = ('{"type":"api-request', '{"type":"file-history', '{"type":"mode"', '{"type":"permission-mode"',
               '{"type":"atis', '{"type":"last-prompt"', '{"type":"ai-title"', '{"type":"tools-used"',
               '{"type":"queue-operation"')
WEEK = ["월", "화", "수", "목", "금", "토", "일"]

# Heuristic task types, matched on what the user asked (Korean + English).
TASKS = [
    ("리뷰", r"리뷰|review|검토|봐\s*줘|봐바"),
    ("버그·디버깅", r"버그|에러|오류|안\s*돼|안\s*됨|깨|fail|error|bug|debug|왜\s"),
    ("구현·수정", r"구현|만들|추가|수정|고쳐|바꿔|implement|add|fix|change|refactor|리팩"),
    ("문서·글", r"문서|정리|써\s*줘|작성|html|md|readme|설명|docs?|pr\s*본문|릴리즈"),
    ("계획·설계", r"계획|설계|plan|방향|어떻게\s*생각|의견|고민|아키텍"),
    ("조사·질문", r"뭐야|무엇|알려|찾아|search|조사|확인해|어디"),
    ("운영·배포", r"배포|deploy|올려|업로드|merge|머지|릴리스|release|커밋|commit|push"),
]
CORRECTION = re.compile(r"^\s*(아니|그게\s*아니|아냐|왜\s|다시|말고|틀|no[,.\s]|wrong|don't|stop|again|i said)", re.I)
APPROVAL = re.compile(r"^\s*(ㄱ+|ㅇㅇ|ㅇㅋ|응|네|넹|ok|okay|좋아|좋은데|굿|진행|go|yes|y)\W*$", re.I)


def repo_of_cwd(cwd):
    """Repo name from the working directory; worktrees count toward their repo."""
    if not cwd:
        return None
    cwd = re.split(r"/\.claude/worktrees/|/\.worktrees/", cwd)[0].rstrip("/")
    if cwd.startswith(("/private/tmp", "/tmp", "/var/folders")):
        return "(임시 작업 폴더)"
    return os.path.basename(cwd) or cwd


def repo_of(project_dir):
    name = project_dir.lstrip("-")
    name = re.sub(r"--claude-worktrees-.*$", "", name)          # worktrees count toward their repo
    if name.startswith("private-tmp-"):
        return "(임시 작업 폴더)"
    parts = [p for p in name.split("-") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else name


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


NOT_TYPED = ("<local-command", "<task-notification", "<artifact-content-authored-by-others", "<bash-input",
             "<bash-stdout", "<bash-stderr", "Caveat:", "This session is being continued", "(Bash completed")


def is_automated(rec):
    """Started by a script. Claude Desktop marks typed prompts promptSource "sdk" too, so the entrypoint decides."""
    entry = rec.get("entrypoint")
    return entry.startswith("sdk") if entry else rec.get("promptSource") == "sdk"


def is_real_prompt(rec, txt):
    """A request the person typed: not a background-task notice, a shell echo or a note the app added."""
    if rec.get("isMeta") or rec.get("isSidechain") or rec.get("promptSource") == "system":
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        return False
    c = rec.get("message", {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    t = txt.strip()
    return bool(t) and not t.startswith(NOT_TYPED)


def scan(days):
    cutoff = dt.datetime.now().timestamp() - days * 86400
    S = {"sessions": {}, "prompts": [], "tools": collections.Counter(), "tool_errors": 0, "tool_calls": 0,
         "skills": collections.Counter(), "agents": collections.Counter(), "denied": 0, "prs": 0,
         "commits": 0, "interrupts": 0, "asked": 0, "mcp": collections.Counter(), "pr_urls": set(),
         "automated": 0}
    if not os.path.isdir(ROOT):
        sys.exit(f"세션 기록 폴더가 없습니다: {ROOT}")
    for proj in sorted(os.listdir(ROOT)):
        pdir = os.path.join(ROOT, proj)
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(pdir, fn)
            if os.path.getmtime(path) < cutoff:
                continue
            sid = fn[:-6]
            sess = {"repo": repo_of(proj), "times": [], "prompts": 0, "subagents": 0, "auto": None,
                    "plens": [], "calls": [], "look": 0, "make": 0, "ask_look": 0, "ask_make": 0,
                    "edited": False, "checked": False}
            local = {"tools": collections.Counter(), "skills": collections.Counter(), "agents": collections.Counter(),
                     "mcp": collections.Counter(), "tool_errors": 0, "tool_calls": 0, "denied": 0, "interrupts": 0,
                     "asked": 0, "commits": 0, "prompts": [], "prs": set()}
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith(SKIP_PREFIX):
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    typ = rec.get("type")
                    ts = rec.get("timestamp")
                    when = None
                    if ts:
                        try:
                            when = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
                        except ValueError:
                            when = None
                    if when and when.timestamp() < cutoff:
                        continue
                    if typ == "pr-link":
                        local["prs"].add(rec.get("prUrl"))
                        continue
                    if typ == "user" and sess["auto"] is None and not rec.get("isSidechain"):
                        sess["auto"] = is_automated(rec)
                        sess["repo"] = repo_of_cwd(rec.get("cwd")) or sess["repo"]
                    if typ == "user":
                        c = rec.get("message", {}).get("content")
                        if isinstance(c, list):
                            for b in c:
                                if isinstance(b, dict) and b.get("type") == "tool_result":
                                    if b.get("is_error"):
                                        local["tool_errors"] += 1
                                    bt = json.dumps(b.get("content", ""))[:300]
                                    if "doesn't want to proceed" in bt or "rejected" in bt:
                                        local["denied"] += 1
                        txt = text_of(c)
                        if "[Request interrupted" in txt:
                            local["interrupts"] += 1
                            continue
                        if not is_real_prompt(rec, txt) or not when:
                            continue
                        cmd = re.search(r"<command-name>/?([\w:-]+)</command-name>", txt)
                        if cmd:
                            local["skills"]["/" + cmd.group(1)] += 1
                            args = re.search(r"<command-args>(.*?)</command-args>", txt, re.S)
                            txt = args.group(1) if args else ""      # a slash command counts as a request only with words after it
                        clean = re.sub(r"<[^>]+>", " ", txt).strip()
                        if not clean:
                            continue
                        sess["times"].append(when)
                        sess["prompts"] += 1
                        sess["plens"].append(len(clean))
                        sess["calls"].append(0)
                        kind = intent(clean)
                        if kind:
                            sess["ask_" + kind] += 1
                        local["prompts"].append({"sid": sid, "when": when, "text": clean})
                    elif typ == "assistant" and not rec.get("isSidechain"):
                        if when:
                            sess["times"].append(when)
                        for b in rec.get("message", {}).get("content", []) or []:
                            if not isinstance(b, dict) or b.get("type") != "tool_use":
                                continue
                            name = b.get("name", "?")
                            local["tool_calls"] += 1
                            if sess["calls"]:
                                sess["calls"][-1] += 1
                            act = action_kind(name, b.get("input", {}) or {})
                            if act == "make":
                                sess["make"] += 1
                                sess["edited"] = True
                            elif act == "check":
                                sess["look"] += 1
                                if sess["edited"]:
                                    sess["checked"] = True
                            elif act == "look":
                                sess["look"] += 1
                            if name.startswith("mcp__"):
                                local["mcp"][name.split("__")[1]] += 1
                                name = "MCP"
                            local["tools"][name] += 1
                            inp = b.get("input", {}) or {}
                            if name == "Skill":
                                local["skills"][inp.get("skill", "?")] += 1
                            elif name in ("Agent", "Task"):
                                local["agents"][inp.get("subagent_type") or "general"] += 1
                                sess["subagents"] += 1
                            elif name == "AskUserQuestion":
                                local["asked"] += 1
                            elif name == "Bash" and re.search(r"\bgit\s+commit\b", inp.get("command", "")):
                                local["commits"] += 1
            if not sess["prompts"]:
                continue
            if sess["auto"]:
                S["automated"] += 1           # scripts, cron, hooks: not how you work by hand
                continue
            S["sessions"][sid] = sess
            for p in local["prompts"]:
                p["repo"] = sess["repo"]
                S["prompts"].append(p)
            for k in ("tools", "skills", "agents", "mcp"):
                S[k].update(local[k])
            for k in ("tool_errors", "tool_calls", "denied", "interrupts", "asked", "commits"):
                S[k] += local[k]
            S["pr_urls"] |= {u for u in local["prs"] if u}
    return S


LOOK_TOOLS = {"Read", "Grep", "Glob", "WebFetch", "WebSearch", "LSP"}
MAKE_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
CHECK_RE = re.compile(r"pytest|\btest\b|npm\s+(run\s+)?(test|lint|build)|\bmake\s+(test|check)|ruff|mypy|eslint|\btsc\b|jest|vitest|"
                      r"go\s+test|cargo\s+test|density\.py|self-test|lint\.py|playwright|\bcurl\s|git\s+diff")
MAKE_RE = re.compile(r"sed\s+-i|(^|[^2&])>\s*[\w~/.\"$]|\btee\b|git\s+(commit|push|merge|rebase|apply|cherry-pick)|"
                     r"\bmkdir\b|\brm\s|\bmv\s|\bcp\s|install\b|cat\s*>|<<\s*['\"]?EOF")
LOOK_RE = re.compile(r"\bls\b|\bcat\b|\bhead\b|\btail\b|\bgrep\b|\brg\b|\bfind\b|git\s+(log|show|status|blame)|\bwc\b|sed\s+-n|\bjq\b")


# What a request asks for: to look (read, check, explain, a question) or to make (change, create, ship).
# Korean puts the main verb last, so the last action word decides. Checked by hand on 150 of one
# person's requests: 82% of look/make requests classified right, 79% of the classified ones right.
ASK_LOOK = re.compile(
    r"확인|체크|점검|검토|리뷰|조사|분석|찾아|살펴|읽어|알려|설명|비교|디브리프|복기|스모크|테스트\s*해|"
    r"보여\s*줘|보여\s*줄래|(?<![해어아여쳐워져겨])(봐\s*줘|봐\s*바|바바|봐봐)|"
    r"실패|에러|오류|안\s*됨|안\s*돼|안\s*뜸|깨져|깨짐|걸림|이상해|"
    r"\bcheck|\breview|\bexplain|\bwhy\b|\blook\b|\bfind\b|\bsee\b|smoke|debrief", re.I)
ASK_MAKE = re.compile(
    r"만들|추가\s*해|추가하|넣어|넣고|넣자|빼\s*줘|빼고|빼자|고쳐|고치|수정\s*해|수정하|구현|바꿔|바꾸|변경\s*해|"
    r"작성\s*(해|하|좀)|첨부|조치|써\s*줘|써\s*바|써봐|지워|삭제\s*해|올려|배포|적용|반영|업데이트|업뎃|갱신|생성|정리\s*해|정리하자|"
    r"푸시|push|커밋|commit|머지\s*해|리베이스|rebase|돌려|옮기|붙여|그려|합쳐|나눠|통일|열어\s*(둬|두)|"
    r"\badd\b|\bfix\b|\bimplement|\bcreate|\bwrite\b|\bupdate|\bchange\b|\bremove|\bsend\b|\brun\b|\bdeploy|\bmake\b|\bbuild\b", re.I)
ASK_PROPOSE = re.compile(r"좋을\s*듯|필요할\s*듯|맞을\s*듯|좋겠|되어야|있어야|하도록|되도록|키도록", re.I)   # a proposal asks for a change, even with "?"
ASK_QUESTION = re.compile(r"\?|([까냐지가]|(?<!구)나)\s*$|거임|건데|던데|려나|을지|ㄹ지|할지|일지|는지|인지|어케|어떻게|어떠|어때|뭐지|뭔데|뭐임|누군|아님|않나|없나|있나|되나|맞나|궁금", re.I)


def intent(t):
    """look, make or None for one request."""
    t = t.strip()
    if not t or APPROVAL.match(t):
        return None
    last = None
    for kind, rx in (("look", ASK_LOOK), ("make", ASK_MAKE), ("propose", ASK_PROPOSE)):
        for m in rx.finditer(t):
            last = max(last or (-1, ""), (m.start(), kind))
    if not last:
        return "look" if ASK_QUESTION.search(t) else None
    if last[1] == "propose":
        return "make"
    near = t[last[0]:last[0] + 20]                    # "추가되는 api는 어케되지?" asks; "고쳐줄래?" requests
    if last[1] == "make" and ASK_QUESTION.search(near) and not re.search(r"줄래|줘|주셔|할래|해바|해봐", near):
        return "look"
    return last[1]


def action_kind(name, inp):
    """look (read/search), make (change files or publish), check (run tests, linters, previews) or None."""
    if name in LOOK_TOOLS:
        return "look"
    if name in MAKE_TOOLS:
        return "make"
    if name == "Bash":
        cmd = inp.get("command", "")
        if CHECK_RE.search(cmd):
            return "check"
        if MAKE_RE.search(cmd):
            return "make"
        if LOOK_RE.search(cmd):
            return "look"
        return None
    if name.startswith("mcp__"):
        low = name.lower()
        if any(w in low for w in ("upload", "publish", "create", "update", "write", "send")):
            return "make"
        if "chrome" in low or "screenshot" in low:
            return "check"
        return "look"
    if name == "Artifact":
        return "make"
    return None


def active_minutes(times, gap=30):
    times = sorted(times)
    total = 0.0
    for a, b in zip(times, times[1:]):
        d = (b - a).total_seconds() / 60
        if d <= gap:
            total += d
    return total


def summarize(S, days):
    P = S["prompts"]
    sess = S["sessions"]
    heat = [[0] * 24 for _ in range(7)]
    for p in P:
        heat[p["when"].weekday()][p["when"].hour] += 1
    repos = collections.Counter(p["repo"] for p in P)
    lens = [len(p["text"]) for p in P]
    first = collections.defaultdict(list)          # the first three prompts say what a session was for
    for p in sorted(P, key=lambda x: x["when"]):
        if len(first[p["sid"]]) < 3:
            first[p["sid"]].append(p["text"])
    first = {k: " ".join(v) for k, v in first.items()}
    task = collections.Counter()
    for t in first.values():
        for name, pat in TASKS:
            if re.search(pat, t, re.I):
                task[name] += 1
                break
        else:
            task["분류 안 됨"] += 1
    mins = [active_minutes(s["times"]) for s in sess.values()]
    hangul = sum(1 for p in P if re.search(r"[가-힣]", p["text"]))
    return {
        "days": days,
        "generated": dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"),
        "sessions": len(sess),
        "active_days": len({p["when"].date() for p in P}),
        "prompts": len(P),
        "active_hours": round(sum(mins) / 60, 1),
        "median_session_min": round(statistics.median(mins), 0) if mins else 0,
        "long_sessions": sum(1 for m in mins if m >= 240),
        "prompts_per_session": round(len(P) / len(sess), 1) if sess else 0,
        "heat": heat,
        "repos": repos.most_common(8),
        "repo_count": len(repos),
        "tasks": task.most_common(),
        "median_prompt_chars": int(statistics.median(lens)) if lens else 0,
        "short_prompt_share": round(100 * sum(1 for n in lens if n <= 10) / len(lens)) if lens else 0,
        "long_prompt_share": round(100 * sum(1 for n in lens if n >= 300) / len(lens)) if lens else 0,
        "korean_share": round(100 * hangul / len(P)) if P else 0,
        "corrections": sum(1 for p in P if CORRECTION.search(p["text"])),
        "approvals": sum(1 for p in P if APPROVAL.search(p["text"])),
        "interrupts": S["interrupts"],
        "asked": S["asked"],
        "tools": S["tools"].most_common(10),
        "tool_calls": S["tool_calls"],
        "tool_error_pct": round(100 * S["tool_errors"] / S["tool_calls"], 1) if S["tool_calls"] else 0,
        "denied": S["denied"],
        "skills": S["skills"].most_common(10),
        "agents": S["agents"].most_common(6),
        "sessions_with_subagents": sum(1 for s in sess.values() if s["subagents"]),
        "mcp": S["mcp"].most_common(6),
        "type": S.get("type"),
        "commits": S["commits"],
        "prs": len(S["pr_urls"]),
        "automated": S["automated"],
    }


# ---------- work-style type (self-referenced, v0) ----------
# Each axis is a continuous score; the letter only names the side of a fixed midpoint.
# Midpoints come from the axis definition (50% splits) or, where none exists, a published
# figure; all are v0 starting values, to be tuned once people say whether the type fits.
AXES = [
    # key, left letter, right letter, left name, right name, cut, band (lo, hi), unit, how it is measured
    ("spec", "B", "R", "먼저 다 적기", "짧게 시작하기", 0.5, (0.4, 0.6), "%",
     "세션의 처음 요청 10개에 쓴 글 중 처음 3개에 쓴 비율의 세션 중앙값 (요청 10개 이상인 세션). 고르게 쓰면 30%"),
    ("deleg", "D", "H", "크게 맡기기", "같이 움직이기", 8, (6, 11), "회",
     "일을 맡긴 요청 하나에 Claude가 이어서 쓴 도구 횟수의 평균, 한 요청은 50회까지만 셈 (기준 8: 공개 연구의 평균 숙련 12회·입문 5회 사이)"),
    ("explore", "X", "M", "살펴보기", "바로 만들기", 0.6, (0.5, 0.7), "%",
     "Claude가 고치기 전에 읽고 찾아본 정도: 읽기·검색 도구 횟수 ÷ (읽기·검색 + 파일 바꾸기). 내가 시킨 말이 아니라 Claude가 한 일을 셉니다"),
    ("verify", "V", "G", "확인하고 넘어가기", "넘어가고 고치기", 0.5, (0.4, 0.6), "%",
     "파일을 바꾼 세션 중 바꾼 뒤 테스트·린트·미리보기 등을 돌린 세션의 비율"),
]
POLE = {
    "B": ("할 일을 처음에 다 적어 두고 시작해", "처음 요청이 길고 구체적이라 다시 설명할 일이 적음",
          "처음에 못 본 것은 끝까지 놓치기 쉬움", "긴 요청 끝에 「모르는 게 있으면 먼저 물어봐」 한 줄"),
    "R": ("짧게 던지고 일단 시작해", "빨리 시작하고 결과를 보며 방향을 정함",
          "처음에 안 적은 조건이 나중에 바로잡기로 돌아옴", "첫 요청에 「무엇이 되면 끝인지」 한 줄만 먼저"),
    "D": ("큰 덩어리를 통째로 맡겨", "한 번에 많이 진행되고 내 시간이 적게 듦",
          "중간을 안 보면 틀린 방향으로 멀리 감", "맡기기 전에 「중간에 멈춰서 보여 줄 지점」을 정하기"),
    "H": ("한 단계씩 같이 움직여", "틀린 방향을 일찍 잡음",
          "내가 자리를 비우면 일이 멈춤", "반복되는 확인은 스킬이나 체크리스트로 넘기기"),
    "X": ("고치기 전에 충분히 살펴봐", "원인을 제대로 찾고 고침",
          "살피느라 시작이 늦어짐", "「먼저 하나만 고쳐 보고 판단」을 시도"),
    "M": ("바로 만들어 보고 판단해", "결과가 빨리 나옴",
          "같은 곳을 여러 번 고치게 됨", "고치기 전에 관련 파일을 먼저 읽게 하기"),
    "V": ("끝났다는 말보다 확인 결과를 믿어", "넘긴 결과물의 품질이 고름",
          "확인에 시간이 들고 작은 일도 무거워짐", "확인을 자동화해 두고(훅·스크립트) 결과만 보기"),
    "G": ("일단 넘어가고 문제가 나오면 고쳐", "속도가 빠름",
          "나중에 터진 문제가 더 비쌈", "파일을 바꾼 세션은 끝내기 전에 테스트 하나는 돌리기"),
}
NAMES = {   # one name per type: the noun follows the first two letters, the adjective the last two
    "BDXV": "치밀한 지휘자", "BDXG": "대범한 기획자", "BDMV": "철저한 감독자", "BDMG": "과감한 추진자",
    "BHXV": "신중한 설계자", "BHXG": "진지한 연구자", "BHMV": "단단한 제작자", "BHMG": "부지런한 실행자",
    "RDXV": "유연한 조율자", "RDXG": "호기심 가득한 탐험자", "RDMV": "든든한 운영자", "RDMG": "민첩한 개척자",
    "RHXV": "세심한 동행자", "RHXG": "기발한 실험자", "RHMV": "섬세한 세공자", "RHMG": "경쾌한 연주자",
}
MIN_SESSIONS, MIN_DAYS = 20, 14


def axis_values(sessions):
    spec = [sum(s["plens"][:3]) / sum(s["plens"][:10]) for s in sessions if len(s["plens"]) >= 10 and sum(s["plens"][:10])]
    # the published 12 / 5 figures are means, so compare a mean; cap runaway requests so a few do not decide it
    calls = [min(c, 50) for s in sessions for c in s["calls"] if c > 0]   # requests that handed work over
    look = sum(s["look"] for s in sessions)
    make = sum(s["make"] for s in sessions)
    edited = [s for s in sessions if s["edited"]]
    return {
        "spec": statistics.median(spec) if spec else None,          # the typical session, not a few very long first asks
        "deleg": statistics.mean(calls) if calls else None,
        "explore": look / (look + make) if look + make else None,
        "verify": sum(1 for s in edited if s["checked"]) / len(edited) if edited else None,
        # half of my requests were sent in sessions at least this long (a plain median hides a few huge sessions)
        "session_len": statistics.median([len(s["plens"]) for s in sessions for _ in s["plens"]]) if any(s["plens"] for s in sessions) else None,
        "ask_look": (lambda L, M: L / (L + M) if L + M else None)(sum(s["ask_look"] for s in sessions),
                                                                  sum(s["ask_make"] for s in sessions)),
    }


def work_type(cur, prev, n_sessions, n_days):
    T = _work_type(cur, prev, n_sessions, n_days)
    T["ask_look"] = {"value": cur.get("ask_look"), "prev": prev.get("ask_look")}   # candidate signal for X/M, shown not scored
    T["session_len"] = {"value": cur.get("session_len"), "prev": prev.get("session_len")}   # candidate axis: one long session vs one per task
    return T


def _work_type(cur, prev, n_sessions, n_days):
    rows = []
    for key, l, r, ln, rn, cut, (lo, hi), unit, how in AXES:
        v = cur.get(key)
        side = None if v is None else (l if v >= cut else r)
        rows.append({"key": key, "left": l, "right": r, "lname": ln, "rname": rn, "cut": cut, "band": (lo, hi),
                     "unit": unit, "how": how, "value": v, "prev": prev.get(key), "side": side,
                     "balanced": v is not None and lo <= v <= hi})
    enough = n_sessions >= MIN_SESSIONS and n_days >= MIN_DAYS and all(x["side"] for x in rows)
    if not enough:
        return {"code": None, "rows": rows, "reason": f"세션 {n_sessions}개 · 일한 날 {n_days}일 (유형은 세션 {MIN_SESSIONS}개, {MIN_DAYS}일 이상부터)"}
    L = [x["side"] for x in rows]
    code = "".join(L)
    name = NAMES[code]
    shown = " ".join(f"{x['left']}/{x['right']}" if x["balanced"] else x["side"] for x in rows)
    near = []                                        # a balanced axis could read either way: name the type one letter over
    for i, x in enumerate(rows):
        if x["balanced"]:
            other = x["right"] if x["side"] == x["left"] else x["left"]
            alt = code[:i] + other + code[i + 1:]
            near.append({"code": alt, "name": NAMES[alt]})
    return {"code": code, "shown": shown, "name": name, "rows": rows, "near": near}


# ---------- page ----------
CSS = """
:root{--bg:#f7f8fa;--surface:#fff;--fg:#1b2230;--muted:#5d6676;--line:#dde1e8;--accent:#2b55c7;--accent-bg:#e6ecfb;
--ok:#1f7a55;--ok-bg:#e4f3ec;--bad:#b8343e;--warn:#9a6a00;--old:#8b93a1;--old-bg:#eceff3;--mark:rgba(255,214,0,.42);
--font:"IBM Plex Sans KR",-apple-system,BlinkMacSystemFont,"Pretendard","Apple SD Gothic Neo","Malgun Gothic",sans-serif}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#12161d;--surface:#1a2029;--fg:#e4e8ef;--muted:#9aa3b2;--line:#2c3442;
--accent:#8aa8ff;--accent-bg:#1f2b47;--ok:#6cc79f;--ok-bg:#17271f;--bad:#ef8a92;--warn:#e0b65a;--old:#6f7887;--old-bg:#222833;--mark:rgba(255,214,0,.26);color-scheme:dark}}
:root[data-theme="dark"]{--bg:#12161d;--surface:#1a2029;--fg:#e4e8ef;--muted:#9aa3b2;--line:#2c3442;
--accent:#8aa8ff;--accent-bg:#1f2b47;--ok:#6cc79f;--ok-bg:#17271f;--bad:#ef8a92;--warn:#e0b65a;--old:#6f7887;--old-bg:#222833;--mark:rgba(255,214,0,.26);color-scheme:dark}
*{box-sizing:border-box}
body{margin:0 auto;padding:3rem max(16px,env(safe-area-inset-right,0px)) 4.5rem max(16px,env(safe-area-inset-left,0px));max-width:52rem;
background:var(--bg);color:var(--fg);font-family:var(--font);font-size:15px;line-height:1.7;word-break:keep-all;overflow-wrap:break-word}
header,section,aside{display:flex;flex-direction:column;gap:.8rem;margin-top:3.2rem;min-width:0}header{margin-top:0}
.eyebrow{font-size:.8rem;font-weight:700;color:var(--accent);letter-spacing:.04em}
h1{font-size:1.8rem;line-height:1.3;margin:0}h2{font-size:1.22rem;line-height:1.4;margin:0}p{margin:0}
.meta{font-size:.78rem;color:var(--muted)}mark{background:linear-gradient(transparent 55%,var(--mark) 55%);color:inherit}
.tldr{border:1px solid var(--accent);background:var(--accent-bg);border-radius:10px;padding:.8rem 1rem}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:.7rem .85rem}
.tile .n{font-size:1.35rem;font-weight:800;font-variant-numeric:tabular-nums}.tile .l{font-size:.8rem;color:var(--muted)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.9rem;background:var(--surface);border:1px solid var(--line);border-radius:8px;overflow:hidden}
th,td{text-align:left;vertical-align:top;padding:.5rem .7rem;border-bottom:1px solid var(--line)}tr:last-child td{border-bottom:0}
th{font-size:.78rem;color:var(--muted);font-weight:500}td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
svg{display:block;width:100%;height:auto}svg text{font-family:var(--font);fill:var(--fg);font-size:12px}svg .mu{fill:var(--muted)}
figcaption{color:var(--muted);font-size:.86rem;margin-top:.4rem}figure{margin:0}
details{border-top:1px solid var(--line);padding-top:.5rem}summary{cursor:pointer;color:var(--muted);font-size:.9rem}
details>div{padding-top:.6rem;display:flex;flex-direction:column;gap:.6rem}
.find{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:.8rem 1rem;display:flex;flex-direction:column;gap:.3rem}
.find .k{font-size:.76rem;font-weight:700;color:var(--accent)}
.part{font-size:.78rem;font-weight:700;color:var(--muted);letter-spacing:.06em;margin-bottom:-.4rem}
code{background:var(--accent-bg);padding:1px 5px;border-radius:4px;font-size:.88em}
svg .b{font-weight:700}ul{margin:0;padding-left:1.2rem;display:flex;flex-direction:column;gap:.4rem}
@media (max-width:640px){.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
"""


def esc(x):
    return html.escape(str(x))


def bars(rows, width=760, label_w=200, color="var(--accent)", unit=""):
    if not rows:
        return "<p class=\"meta\">없음</p>"
    top = max(v for _, v in rows) or 1
    h = 26 * len(rows) + 6
    out = [f'<svg viewBox="0 0 {width} {h}" role="img" aria-label="막대 그래프">']
    for i, (k, v) in enumerate(rows):
        y = 6 + i * 26
        w = (width - label_w - 70) * v / top
        out.append(f'<text x="0" y="{y + 14}">{esc(k)[:28]}</text>'
                   f'<rect x="{label_w}" y="{y}" width="{max(w, 1):.0f}" height="18" rx="4" fill="{color}"/>'
                   f'<text x="{label_w + w + 6:.0f}" y="{y + 14}" class="mu">{v}{unit}</text>')
    out.append("</svg>")
    return "".join(out)


def heatmap(heat):
    top = max(max(r) for r in heat) or 1
    cw, ch, lx, ty = 28, 22, 26, 18
    out = [f'<svg viewBox="0 0 {lx + 24 * cw + 4} {ty + 7 * ch + 4}" role="img" aria-label="요일과 시간대별 요청 수">']
    for hr in range(0, 24, 3):
        out.append(f'<text x="{lx + hr * cw + 2}" y="12" class="mu">{hr}시</text>')
    for d in range(7):
        out.append(f'<text x="0" y="{ty + d * ch + 15}" class="mu">{WEEK[d]}</text>')
        for hr in range(24):
            v = heat[d][hr]
            op = 0.06 if v == 0 else 0.18 + 0.82 * v / top
            out.append(f'<rect x="{lx + hr * cw}" y="{ty + d * ch}" width="{cw - 3}" height="{ch - 3}" rx="3" '
                       f'fill="var(--accent)" opacity="{op:.2f}"><title>{WEEK[d]} {hr}시: {v}건</title></rect>')
    out.append("</svg>")
    return "".join(out)


def fmt(v, unit):
    if v is None:
        return "-"
    return f"{v * 100:.0f}%" if unit == "%" else f"{v:.0f}{unit}"


def axis_pos(v, unit):
    """0..1 along an axis: shares as they are, counts on a log scale from 1 to 40."""
    if v is None:
        return 0.0
    if unit == "%":
        return max(0.0, min(1.0, v))
    return max(0.0, min(1.0, math.log(max(v, 1)) / math.log(40)))


def ask_line(T):
    a = T.get("ask_look") or {}
    if a.get("value") is None:
        return session_line(T)
    return (f"<p>참고 · 살펴보기 축의 후보 신호: 내 요청 중 살펴보라는 요청(확인·리뷰·질문)이 "
            f"{fmt(a['value'], '%')}, 만들라는 요청이 {fmt(1 - a['value'], '%')}입니다 (지난 기간 {fmt(a.get('prev'), '%')}). "
            f"지금 X/M 글자는 Claude가 한 일로 정하고, 이 값은 비교용으로만 보여 줍니다.</p>" + session_line(T))


def session_line(T):
    s = T.get("session_len") or {}
    if s.get("value") is None:
        return ""
    prev = "-" if s.get("prev") is None else f"{s['prev']:.0f}개"
    return (f"<p>참고 · 축 후보: 내 요청의 절반은 요청 {s['value']:.0f}개 이상인 세션에서 보냈습니다 (지난 기간 {prev}). "
            f"한 세션에 몰아서 쓰는지, 작업마다 끊어서 쓰는지를 봅니다. 아직 유형에는 넣지 않았습니다.</p>")


def type_section(T):
    if not T:
        return ""
    bars_svg = []
    near_by_axis = {}
    if T.get("code"):
        for i, x in enumerate(T["rows"]):
            if x["balanced"]:
                other = x["right"] if x["side"] == x["left"] else x["left"]
                alt = T["code"][:i] + other + T["code"][i + 1:]
                near_by_axis[x["key"]] = f" · 균형, {other} 쪽이면 {NAMES[alt]}"
    for x in T["rows"]:
        lo, hi = x["band"]
        W, X0 = 520, 120
        def px(v, unit=x["unit"]):
            return X0 + W * (1 - axis_pos(v, unit))  # left pole on the left
        mark = "" if x["value"] is None else f'<circle cx="{px(x["value"]):.0f}" cy="22" r="7" fill="var(--accent)"/>'
        prev = "" if x["prev"] is None else f'<circle cx="{px(x["prev"]):.0f}" cy="22" r="5" fill="none" stroke="var(--old)" stroke-width="2"/>'
        bars_svg.append(f"""<figure><svg viewBox="0 0 760 48" role="img" aria-label="{esc(x['lname'])} 대 {esc(x['rname'])}: 이번 {fmt(x['value'], x['unit'])}, 지난 기간 {fmt(x['prev'], x['unit'])}">
<text x="0" y="26" class="b">{x['left']} {esc(x['lname'])}</text>
<rect x="{X0}" y="18" width="{W}" height="8" rx="4" fill="var(--old-bg)"/>
<rect x="{px(hi):.0f}" y="14" width="{px(lo) - px(hi):.0f}" height="16" rx="4" fill="var(--accent-bg)"/>
<line x1="{px(x['cut']):.0f}" y1="10" x2="{px(x['cut']):.0f}" y2="34" stroke="var(--muted)" stroke-dasharray="3 3"/>
{prev}{mark}
<text x="{X0 + W + 12}" y="26" class="b">{x['right']} {esc(x['rname'])}</text>
<text x="{X0}" y="46" class="mu">이번 {fmt(x['value'], x['unit'])} · 지난 기간 {fmt(x['prev'], x['unit'])}{near_by_axis.get(x['key'], ' · 균형' if x['balanced'] else '')}</text>
</svg></figure>""")
    detail = "".join(f"<tr><td>{x['left']}/{x['right']}</td><td>{esc(x['how'])}</td><td class=\"n\">기준 {fmt(x['cut'], x['unit'])}</td></tr>" for x in T["rows"])
    if not T.get("code"):
        head = f"<h2>업무 스타일 유형: 아직 판단하기에 기록이 적음</h2><p>{esc(T['reason'])}. 축별 점수만 보여 줍니다.</p>"
        voice = ""
    else:
        even = [x for x in T["rows"] if x["balanced"]]
        letters = "·".join(x["side"] for x in even)
        head = f"<h2>업무 스타일 유형: {esc(T['code'])} · {esc(T['name'])}</h2>" + (
            f"<p class=\"meta\">{letters}{'은' if even[-1]['side'] in 'RM' else '는'} 기준선 바로 옆이라 다음 달엔 바뀔 수 있습니다.</p>" if even else "")
        voice = "".join(f"<li><b>{c}</b> 「{esc(POLE[c][0])}」 — 강점: {esc(POLE[c][1])}. 대가: {esc(POLE[c][2])}. 해 볼 것: {esc(POLE[c][3])}.</li>" for c in T["code"])
        voice = f"<p>축마다 내 숫자가 기준선의 어느 쪽에 있는지로 정했습니다. 파란 점이 이번 기간, 빈 점이 지난 기간입니다.</p>"+ "".join(bars_svg) + f"<details><summary>글자마다 강점·대가·해 볼 것</summary><div><ul>{voice}</ul></div></details>"
        return f"""<section>
  <div class="part">유형 · {VERSION} 기준</div>
  {head}
  {voice}
  <details><summary>축을 재는 방법과 기준선</summary><div>
    <div class="scroll"><table><tr><th>축</th><th>재는 것</th><th>기준</th></tr>{detail}</table></div>
    {ask_line(T)}
    <p>글자는 연속 점수가 기준선 어느 쪽인지를 부르는 이름일 뿐입니다. 연한 파란 구간 안이면 「균형」으로 두 글자를 함께 보여 줍니다. 다른 사람과 비교하지 않고, 내 지난 기간과만 비교합니다.</p>
    <p>이 유형은 최근 기록의 스냅숏이고 성격 검사가 아닙니다. 평가·채용·배치에 쓰지 않습니다. 맞지 않는다고 느끼면 그 축의 숫자와 재는 방법을 먼저 보세요.</p>
  </div></details>
</section>"""
    return f"""<section><div class="part">유형 · {VERSION} 기준</div>{head}{''.join(bars_svg)}</section>"""


def render(R):
    peak = max(((d, h, R["heat"][d][h]) for d in range(7) for h in range(24)), key=lambda x: x[2])
    hours = [sum(R["heat"][d][h] for d in range(7)) for h in range(24)]
    busy = sorted(range(24), key=lambda h: -hours[h])[:3]
    top_repo = R["repos"][0] if R["repos"] else ("-", 0)
    tiles = [(R["sessions"], "세션"), (R["active_days"], f"일한 날 · {R['days']}일 중"),
             (R["prompts"], "보낸 요청"), (R["active_hours"], "활동 시간(시간)")]
    t = "".join(f'<div class="tile"><div class="n">{esc(n)}</div><div class="l">{esc(l)}</div></div>' for n, l in tiles)
    task_rows = [(k, v) for k, v in R["tasks"]]
    how_rows = [
        ("요청 길이 (중앙값)", f"{R['median_prompt_chars']}자"),
        ("10자 이하 짧은 요청", f"{R['short_prompt_share']}%"),
        ("300자 이상 긴 요청", f"{R['long_prompt_share']}%"),
        ("한국어로 쓴 요청", f"{R['korean_share']}%"),
        ("짧은 승인 (ㄱㄱ, ok…)", f"{R['approvals']}건"),
        ("바로잡는 요청 (아니, 다시…)", f"{R['corrections']}건"),
        ("작업 중 끊기 (interrupt)", f"{R['interrupts']}건"),
        ("Claude가 되물은 질문", f"{R['asked']}건"),
    ]
    how = "".join(f"<tr><td>{esc(k)}</td><td class=\"n\">{esc(v)}</td></tr>" for k, v in how_rows)
    deleg = [
        ("서브에이전트를 쓴 세션", f"{R['sessions_with_subagents']}개 / {R['sessions']}개"),
        ("도구 호출", f"{R['tool_calls']}회, 오류 {R['tool_error_pct']}%"),
        ("거절한 도구 실행", f"{R['denied']}건"),
        ("커밋 · PR", f"{R['commits']}회 · {R['prs']}건"),
        ("4시간 넘는 세션", f"{R['long_sessions']}개 (세션 중앙값 {int(R['median_session_min'])}분)"),
    ]
    deleg_t = "".join(f"<tr><td>{esc(k)}</td><td class=\"n\">{esc(v)}</td></tr>" for k, v in deleg)
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>How I Work</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+KR:wght@400;500;700&display=swap">
<style>{CSS}</style></head><body>
<header>
  <div class="eyebrow">how-i-work · 최근 {R['days']}일 · Claude Code 세션 기록 기준</div>
  <h1>내가 일하는 방식</h1>
  <p class="meta">{esc(R['generated'])} · 로컬 전용 · 자동 실행 세션 {R['automated']}개 제외</p>
  <div class="tldr"><!--HOW-I-WORK:TLDR--></div>
  <div class="tiles">{t}</div>
</header>

{type_section(R.get('type'))}

<section>
  <h2>언제: {WEEK[peak[0]]}요일 {peak[1]}시에 가장 많이, 하루 중에는 {', '.join(f'{h}시' for h in busy)}</h2>
  <p>칸 하나가 요일·시간대 1시간이고, 진할수록 그 시간에 보낸 요청이 많습니다.</p>
  <figure>{heatmap(R['heat'])}<figcaption>요청 {R['prompts']}건을 보낸 시각(내 컴퓨터 시간대)으로 셌습니다.</figcaption></figure>
</section>



<section>
  <h2>무엇을: 세션 첫 요청 3개로 본 작업 종류</h2>
  <p>세션마다 첫 요청 3개의 낱말로 나눈 대략의 분류입니다. 한 세션은 한 종류로만 셉니다.</p>
  <div class="scroll"><table><tr><th>작업 종류</th><th>세션</th></tr>{''.join(f'<tr><td>{esc(k)}</td><td class="n">{v}개</td></tr>' for k, v in task_rows)}</table></div>
</section>

<section>
  <h2>어디서: 저장소 {R['repo_count']}곳, 가장 많은 곳은 {esc(top_repo[0])}</h2>
  <p>worktree에서 한 일은 원래 저장소로 합쳐 셌습니다. 요청 수 기준 상위 8곳입니다.</p>
  <figure>{bars(R['repos'], unit='건')}</figure>
</section>

<section>
  <h2>어떻게 시키나: 요청 길이와 주고받는 방식</h2>
  <p>요청 {R['prompts']}건의 모양입니다. 짧은 승인과 바로잡는 요청의 비율이 흐름을 보여 줍니다.</p>
  <div class="scroll"><table><tr><th>무엇</th><th>값</th></tr>{how}</table></div>
</section>

<section>
  <h2>어떻게 맡기나: 도구, 위임, 결과물</h2>
  <p>Claude가 내 세션에서 가장 많이 쓴 도구와, 서브에이전트로 일을 나눠 맡긴 정도입니다.</p>
  <figure>{bars(R['tools'], color='var(--old)', unit='회')}</figure>
  <div class="scroll"><table><tr><th>무엇</th><th>값</th></tr>{deleg_t}</table></div>
  <details><summary>자주 쓴 스킬·명령, 서브에이전트, MCP</summary><div>
    <div class="scroll"><table><tr><th>스킬·명령</th><th>횟수</th></tr>{''.join(f'<tr><td>{esc(k)}</td><td class="n">{v}</td></tr>' for k, v in R['skills']) or '<tr><td>없음</td><td></td></tr>'}</table></div>
    <div class="scroll"><table><tr><th>서브에이전트 종류</th><th>횟수</th></tr>{''.join(f'<tr><td>{esc(k)}</td><td class="n">{v}</td></tr>' for k, v in R['agents']) or '<tr><td>없음</td><td></td></tr>'}</table></div>
    <div class="scroll"><table><tr><th>MCP 서버</th><th>호출</th></tr>{''.join(f'<tr><td>{esc(k)}</td><td class="n">{v}</td></tr>' for k, v in R['mcp']) or '<tr><td>없음</td><td></td></tr>'}</table></div>
  </div></details>
</section>

<!--HOW-I-WORK:FINDINGS-->

<aside>
  <details><summary>이 숫자를 세는 방법</summary><div>
    <p>~/.claude/projects 아래 세션 기록(.jsonl) 중 최근 {R['days']}일에 바뀐 것을 읽었습니다. 서브에이전트 안의 대화와 도구 결과는 요청으로 세지 않습니다.</p>
    <p>활동 시간은 같은 세션 안에서 30분 넘게 끊기지 않은 구간만 더한 값입니다. 작업 종류와 「바로잡는 요청」, 「짧은 승인」은 낱말로 나눈 어림값입니다.</p>
  </div></details>
</aside>
</body></html>
"""


SHARE_DROP = ("repos", "skills", "mcp", "agents")   # names of repos, skills, servers and agents can identify customers or projects


def share_view(R):
    """Numbers only, for a team dashboard: no repo, skill, server or agent names, no prompt text."""
    out = {k: v for k, v in R.items() if k not in SHARE_DROP and k not in ("type", "heat")}   # heat: hour-by-hour activity reads as attendance tracking
    out["schema"] = "how-i-work/2"
    out["version"] = VERSION                  # which cutoffs produced the type; compare only like with like
    out["generated"] = R["generated"][:10]
    out["mcp_calls"] = sum(n for _, n in R["mcp"])
    out["skill_calls"] = sum(n for _, n in R["skills"])
    T = R["type"]
    out["type"] = {"code": T.get("code"), "name": T.get("name"),
                   "axes": {r["key"]: {"value": r["value"], "prev": r["prev"], "side": r["side"],
                                       "balanced": r["balanced"]} for r in T.get("rows", [])},
                   "ask_look": T.get("ask_look"), "session_len": T.get("session_len")}
    return out


# ---------- year in review, from monthly snapshots ----------
def snapshot_month(now=None):
    """The month most of a 30-day window ending now falls in."""
    return ((now or dt.datetime.now()) - dt.timedelta(days=15)).strftime("%Y-%m")


def save_snapshot(R, now=None):
    os.makedirs(SNAPS, exist_ok=True)
    month = snapshot_month(now)
    with open(os.path.join(SNAPS, f"{month}.json"), "w", encoding="utf-8") as f:
        json.dump(dict(share_view(R), month=month), f, ensure_ascii=False, indent=1)
    return month


def load_year(year):
    out = []
    if os.path.isdir(SNAPS):
        for fn in sorted(os.listdir(SNAPS)):
            if fn.startswith(f"{year}-") and fn.endswith(".json"):
                with open(os.path.join(SNAPS, fn), encoding="utf-8") as f:
                    out.append(json.load(f))
    return out


def axis_trend(ax, months):
    key, L, Rt, ln, rn, cut, (lo, hi), unit, _ = ax
    W, X0, H, Y0 = 600, 150, 90, 14
    xs = lambda i: X0 + (W * (i + .5) / 12)
    ys = lambda v: Y0 + H * (1 - axis_pos(v, unit))     # left pole at the top, as it sits on the left in the monthly bars
    pts = [(xs(int(m["month"][5:]) - 1), ys(m["type"]["axes"][key]["value"]), m) for m in months
           if m["type"]["axes"].get(key, {}).get("value") is not None]
    line = " ".join(f"{x:.0f},{y:.0f}" for x, y, _ in pts)
    dots = "".join(f'<circle cx="{x:.0f}" cy="{y:.0f}" r="5" fill="var(--accent)"><title>{m["month"]}: {fmt(m["type"]["axes"][key]["value"], unit)}</title></circle>' for x, y, m in pts)
    ticks = "".join(f'<text x="{xs(i):.0f}" y="{Y0 + H + 18}" class="mu" text-anchor="middle">{i + 1}월</text>' for i in range(12))
    first, last = (pts[0][2], pts[-1][2]) if pts else (None, None)
    say = "" if not pts else f"{fmt(first['type']['axes'][key]['value'], unit)} → {fmt(last['type']['axes'][key]['value'], unit)}"
    return f"""<figure><svg viewBox="0 0 760 {H + 40}" role="img" aria-label="{esc(ln)} 대 {esc(rn)}, 월별: {say}">
<text x="0" y="{Y0 + 5}" class="b">{L} {esc(ln)}</text><text x="0" y="{Y0 + H + 4}" class="b">{Rt} {esc(rn)}</text>
<rect x="{X0}" y="{ys(hi):.0f}" width="{W}" height="{ys(lo) - ys(hi):.0f}" fill="var(--accent-bg)"/>
<line x1="{X0}" y1="{ys(cut):.0f}" x2="{X0 + W}" y2="{ys(cut):.0f}" stroke="var(--muted)" stroke-dasharray="3 3"/>
<polyline points="{line}" fill="none" stroke="var(--accent)" stroke-width="2"/>{dots}{ticks}
</svg><figcaption>{esc(ln)} 대 {esc(rn)}: {say or "기록 없음"}</figcaption></figure>"""


def year_tldr(months, try_first):
    codes = [m["type"]["code"] for m in months if m["type"].get("code")]
    top = collections.Counter(codes).most_common(1)
    head = f"<b>{top[0][0]} · {esc(NAMES[top[0][0]])}</b>{'이' if has_final(NAMES[top[0][0]]) else '가'} {top[0][1]}달로 가장 많았습니다." if top else "유형이 나온 달이 아직 없습니다."
    moved = []
    for key, L, Rt, ln, rn, cut, band, unit, _ in AXES:
        v = [m["type"]["axes"].get(key, {}).get("value") for m in months]
        v = [x for x in v if x is not None]
        if len(v) >= 2:
            moved.append((abs(axis_pos(v[-1], unit) - axis_pos(v[0], unit)), AXIS_NOUN[key], fmt(v[0], unit), fmt(v[-1], unit)))
    if moved:
        d, noun, a, b = max(moved)
        head += f" 가장 많이 움직인 축은 {noun}({a} → {b})입니다."
    return f"{head} 먼저 해 볼 것은 <mark>{esc(try_first)}</mark>입니다."


def render_year(year, months):
    if not months:
        return None
    total = lambda k: sum(m.get(k) or 0 for m in months)
    codes = [m["type"]["code"] for m in months if m["type"].get("code")]
    top = collections.Counter(codes).most_common(1)
    top_code = top[0][0] if top else None
    tiles = [(len(months), "기록된 달"), (total("sessions"), "세션"), (total("prompts"), "보낸 요청"), (f"{total('commits')} · {total('prs')}", "커밋 · PR")]
    t = "".join(f'<div class="tile"><div class="n">{esc(n)}</div><div class="l">{esc(l)}</div></div>' for n, l in tiles)
    rows = "".join(f"<tr><td>{esc(m['month'])}</td><td><b>{esc(m['type'].get('code') or '-')}</b> {esc(m['type'].get('name') or '기록 부족')}</td>"
                   f"<td class=\"n\">{m.get('sessions', 0)}</td><td class=\"n\">{m.get('prompts', 0)}</td><td class=\"n\">{m.get('corrections', 0)}</td></tr>" for m in months)
    head = f"올해 가장 많이 나온 유형은 {top_code} · {NAMES[top_code]}" if top_code else "아직 유형이 나온 달이 없음"
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>How I Work {year}</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+KR:wght@400;500;700&display=swap">
<style>{CSS}</style></head><body>
<header>
  <div class="eyebrow">how-i-work · {year}년 · 월별 스냅숏 {len(months)}개</div>
  <h1>{year}년, 내가 일한 방식</h1>
  <p class="meta">매달 30일 기록을 숫자로만 남긴 스냅숏을 이었습니다 · 로컬 전용</p>
  <div class="tldr"><!--HOW-I-WORK:TLDR--></div>
  <div class="tiles">{t}</div>
</header>
<section>
  <h2>{esc(head)}</h2>
  <p>달마다 나온 유형입니다. 바로잡는 요청은 「아니·다시」처럼 방향을 고친 요청 수입니다.</p>
  <div class="scroll"><table><tr><th>달</th><th>유형</th><th class="n">세션</th><th class="n">요청</th><th class="n">바로잡기</th></tr>{rows}</table></div>
</section>
<section>
  <h2>축마다 한 해 동안 어디로 움직였나</h2>
  <p>점 하나가 한 달입니다. 점선이 기준선, 옅은 띠가 「균형」 구간이고, 위쪽이 왼쪽 글자입니다.</p>
  {''.join(axis_trend(ax, months) for ax in AXES)}
</section>
<!--HOW-I-WORK:FINDINGS-->
<aside><p class="meta">스냅숏 위치: {esc(SNAPS)}. 30일 기록으로 실행할 때마다 그달 파일을 덮어씁니다. 프롬프트·저장소 이름은 들어 있지 않습니다.</p></aside>
</body></html>"""


# ---------- fixed template for the parts Claude writes ----------
# Claude writes only the content (findings JSON); the script lays it out, so everyone's page has the
# same shape: one TL;DR sentence, then exactly 3 improvement cards and 1 card to keep (2 + 1 for a year).
PHRASE = {"B": ("먼저 다 적고", "먼저 다 적습니다"), "R": ("짧게 시작하고", "짧게 시작합니다"),
          "D": ("크게 맡기고", "크게 맡깁니다"), "H": ("한 단계씩 같이 움직이고", "한 단계씩 같이 움직입니다"),
          "X": ("고치기 전에 살펴보고", "고치기 전에 살펴봅니다"), "M": ("바로 만들어 보고", "바로 만들어 봅니다"),
          "V": ("확인한 뒤 넘어가고", "확인한 뒤 넘어갑니다"), "G": ("넘어간 뒤 고치고", "넘어간 뒤 고칩니다")}
AXIS_NOUN = {"spec": "처음 요청", "deleg": "맡기는 크기", "explore": "살펴보기", "verify": "확인"}
LIMITS = {"try_first": 30, "from": 10, "title": 50, "try": 100, "evidence": 400}


def has_final(word):
    c = ord(word[-1]) - 0xAC00
    return 0 <= c < 11172 and c % 28 != 0


def topic(word):
    """word + 은/는, by whether the last syllable has a final consonant."""
    return word + ("은" if has_final(word) else "는")


def describe_type(T):
    rows = [x for x in T["rows"] if x["side"]]
    even = [AXIS_NOUN[x["key"]] for x in rows if x["balanced"]]
    firm = [x["side"] for x in rows if not x["balanced"]]
    parts = []
    if even:
        parts.append(topic("·".join(even)) + (" 균형입니다" if not firm else " 균형이고"))
    for i, c in enumerate(firm):
        parts.append(PHRASE[c][1] if i == len(firm) - 1 else PHRASE[c][0])
    return ", ".join(parts)


def tldr_html(T, try_first):
    tail = f" 먼저 해 볼 것은 <mark>{esc(try_first)}</mark>입니다."
    if not T or not T.get("code"):
        return f"아직 유형을 판단하기에 기록이 적습니다.{tail}"
    return f"<b>{esc(T['code'])} · {esc(T['name'])}</b>: {esc(describe_type(T))}.{tail}"


def check_findings(F, improve=3, keep=1):
    """Problems with Claude's findings JSON, as sentences; empty when it fits the template."""
    errs = []
    cards = F.get("cards", [])
    kinds = [c.get("kind") for c in cards]
    if kinds.count("improve") != improve or kinds.count("keep") != keep or len(cards) != improve + keep:
        errs.append(f"cards: improve {improve}개와 keep {keep}개가 필요합니다 (지금 {kinds})")
    if not F.get("try_first"):
        errs.append("try_first가 비어 있습니다")
    for k, n in LIMITS.items():
        if k == "try_first" and len(F.get(k, "")) > n:
            errs.append(f"try_first가 {n}자를 넘습니다")
    for i, c in enumerate(cards, 1):
        for k in ("from", "title", "try", "evidence"):
            if not c.get(k):
                errs.append(f"카드 {i}: {k}가 비어 있습니다")
            elif len(c[k]) > LIMITS[k]:
                errs.append(f"카드 {i}: {k}가 {LIMITS[k]}자를 넘습니다 ({len(c[k])}자)")
        if c.get("title") and not re.search(r"\d", c["title"]):
            errs.append(f"카드 {i}: 제목에 근거 숫자가 없습니다")
    return errs


def findings_html(F):
    out, n = [], 0
    for c in sorted(F["cards"], key=lambda c: c["kind"] != "improve"):     # improvements first, the keeper last
        src = c["from"]
        if c["kind"] == "improve":
            n += 1
            label = f"개선 후보 {n} · " + (f"{src}의 대가" if src in PHRASE else src)
        else:
            label = "계속할 것 · " + (f"{src}의 강점" if src in PHRASE else src)
        out.append(f"""<section data-kind="reason">
  <div class="part">{esc(label)}</div>
  <h2>{esc(c['title'])}</h2>
  <p>해 볼 것: {esc(c['try'])}</p>
  <details><summary>근거</summary><div><p>{esc(c['evidence'])}</p></div></details>
</section>""")
    return "\n".join(out)


def fill(page, tldr, findings):
    return page.replace("<!--HOW-I-WORK:TLDR-->", tldr).replace("<!--HOW-I-WORK:FINDINGS-->", findings)


def write_tsv(S, path):
    with open(path, "w", encoding="utf-8") as f:
        for p in sorted(S["prompts"], key=lambda x: x["when"]):
            t = re.sub(r"\s+", " ", p["text"])[:160]
            f.write(f"{p['repo']}\t{p['sid'][:8]}\t{p['when'].strftime('%Y-%m-%d %H:%M')}\t{len(p['text'])}\t{t}\n")


def self_test():
    assert repo_of("-Users-a-work-app--claude-worktrees-x") == "work/app"
    assert repo_of("-private-tmp-claude-501--Users-x") == "(임시 작업 폴더)"
    assert repo_of_cwd("/Users/a/src/app2.0/.claude/worktrees/feat-x") == "app2.0"
    assert repo_of_cwd("/private/tmp/x") == "(임시 작업 폴더)"
    assert CORRECTION.search("아니 그게 아니라") and not CORRECTION.search("좋아 진행")
    assert APPROVAL.search("ㄱㄱ") and APPROVAL.search("ok") and not APPROVAL.search("ok 그런데 이건")
    now = dt.datetime(2026, 1, 1, 10, 0)
    assert active_minutes([now, now + dt.timedelta(minutes=10), now + dt.timedelta(minutes=100)]) == 10
    assert is_real_prompt({"message": {"content": "hi"}}, "hi")
    assert not is_automated({"entrypoint": "claude-desktop", "promptSource": "sdk"}) and not is_automated({"entrypoint": "cli"})
    assert is_automated({"entrypoint": "sdk-cli"}) and is_automated({"promptSource": "sdk"})
    assert not is_real_prompt({"isSidechain": True, "message": {"content": "hi"}}, "hi")
    assert action_kind("Read", {}) == "look" and action_kind("Edit", {}) == "make"
    assert action_kind("Bash", {"command": "pytest -q"}) == "check"
    assert action_kind("Bash", {"command": "git commit -m x"}) == "make"
    assert action_kind("Bash", {"command": "ls -la"}) == "look"
    s1 = {"plens": [150, 150, 150] + [30] * 7, "calls": [10, 10, 2, 2], "look": 6, "make": 4, "edited": True, "checked": True,
          "ask_look": 3, "ask_make": 1}
    v = axis_values([s1])
    assert v == {"spec": 450 / 660, "deleg": 6.0, "explore": 0.6, "verify": 1.0, "session_len": 10, "ask_look": 0.75}, v
    assert axis_values([dict(s1, calls=[200, 2])])["deleg"] == 26                # one runaway request is capped at 50
    assert axis_values([s1, dict(s1, plens=[5])])["session_len"] == 10          # weighted by requests: the long session dominates
    assert axis_values([dict(s1, plens=[100] * 9)])["spec"] is None          # fewer than 10 requests: not counted
    T = work_type(v, {}, 25, 15)
    assert T["code"] == "BHXV" and T["name"] == "신중한 설계자" and "D/H" in T["shown"] and "X/M" in T["shown"], T
    assert {n["code"] for n in T["near"]} == {"BDXV", "BHMV"}, T["near"]
    assert work_type(v, {}, 5, 3)["code"] is None
    assert len(NAMES) == 16 and len({n.split()[-1] for n in NAMES.values()}) == 16
    assert all(n.split()[-1].endswith("자") and n.split()[-2].endswith("한") for n in NAMES.values())
    R = {"generated": "2026-01-02 10:00", "repos": [["acme-secret", 3]], "skills": [["s", 2]], "mcp": [["m", 5]],
         "agents": [["a", 1]], "sessions": 3, "heat": [[1]], "type": {"code": None, "rows": [], "reason": "x"}}
    sv = share_view(R)
    assert "acme-secret" not in json.dumps(sv) and sv["mcp_calls"] == 5 and sv["generated"] == "2026-01-02" and "heat" not in sv, sv
    assert snapshot_month(dt.datetime(2026, 12, 3)) == "2026-11" and snapshot_month(dt.datetime(2026, 11, 28)) == "2026-11"
    ax = {k[0]: {"value": .5, "prev": None, "side": None, "balanced": True} for k in AXES}
    ms = [{"month": f"2026-0{i}", "sessions": 10, "prompts": 100, "commits": 1, "prs": 1, "corrections": 2,
           "type": {"code": "RHXV", "name": NAMES["RHXV"], "axes": ax}} for i in (1, 2)]
    page = render_year("2026", ms)
    assert "RHXV" in page and "세심한 동행자" in page and page.count("<polyline") == 4 and render_year("2026", []) is None
    for t, want in (("이 함수 왜 느린지 찾아줘", "look"), ("버튼 색 바꿔줘", "make"), ("추가되는 api는 어케되지?", "look"),
                    ("고쳐줄래?", "make"), ("총 개수는 내 프로젝트로 가면 좋을듯?", "make"), ("테이블 이름 정리해보자", "make"),
                    ("우리 진행사항을 복기해보자", "look"), ("ㄱㄱ", None), ("음 그렇구나", None)):
        assert intent(t) == want, (t, intent(t), want)
    assert not is_real_prompt({"origin": {"kind": "task-notification"}}, "x")
    assert not is_real_prompt({}, "<task-notification>x</task-notification>") and is_real_prompt({}, "버튼 고쳐줘")
    assert "R은 기준선" in type_section(work_type({"spec": .45, "deleg": 3, "explore": .9, "verify": .9}, {}, 25, 15))
    assert topic("맡기는 크기") == "맡기는 크기는" and topic("처음 요청") == "처음 요청은"
    assert "동행자</b>가 " in year_tldr([{"month": "2026-01", "type": {"code": "RHXV", "axes": {}}}], "x")
    T2 = work_type({"spec": .45, "deleg": 7.5, "explore": .72, "verify": .88}, {}, 25, 15)
    assert describe_type(T2) == "처음 요청·맡기는 크기는 균형이고, 고치기 전에 살펴보고, 확인한 뒤 넘어갑니다", describe_type(T2)
    card = lambda k, f: {"kind": k, "from": f, "title": "요청 3건", "try": "x", "evidence": "y"}
    good = {"try_first": "새 세션 열기", "cards": [card("improve", "R"), card("improve", "세션 길이"), card("improve", "H"), card("keep", "V")]}
    assert check_findings(good) == [] and check_findings(dict(good, cards=good["cards"][:3]))
    assert check_findings({"try_first": "a", "cards": [dict(card("keep", "V"), title="숫자 없음")]}, 0, 1)
    h = findings_html(good)
    assert h.index("개선 후보 3 · H의 대가") < h.index("계속할 것 · V의 강점") and "개선 후보 2 · 세션 길이" in h
    print("how-i-work self-check ok")


def main():
    a = sys.argv[1:]
    if "--self-test" in a:
        self_test()
        return
    def opt(name, default):
        return a[a.index(name) + 1] if name in a else default
    F = None
    if "--findings" in a:
        with open(opt("--findings", ""), encoding="utf-8") as f:
            F = json.load(f)
        errs = check_findings(F, *((2, 1) if "--year" in a else (3, 1)))
        if errs:
            sys.exit("findings가 템플릿에 맞지 않습니다:\n- " + "\n- ".join(errs))
    if "--year" in a:
        year = opt("--year", str(dt.date.today().year))
        months = load_year(year)
        page = render_year(year, months)
        if not page:
            sys.exit(f"{year}년 스냅숏이 없습니다: {SNAPS} (30일로 실행할 때마다 그달 파일이 생깁니다)")
        if F:
            page = fill(page, year_tldr(months, F["try_first"]), findings_html(F))
        out = opt("--out", f"how-i-work-{year}.html")
        with open(out, "w", encoding="utf-8") as f:
            f.write(page)
        print(f"wrote {out}: {len(months)} months ({', '.join(m['month'] for m in months)})")
        return
    days = int(opt("--days", "30"))
    out = opt("--out", "how-i-work.html")
    if "--from" in a:                             # lay out findings on numbers already counted, without rescanning
        with open(opt("--from", ""), encoding="utf-8") as f:
            R = json.load(f)
        page = render(R)
        if F:
            page = fill(page, tldr_html(R.get("type"), F["try_first"]), findings_html(F))
        with open(out, "w", encoding="utf-8") as f:
            f.write(page)
        print(f"wrote {out} from {opt('--from', '')}" + (" with findings" if F else ""))
        return
    S2 = scan(days * 2)                           # this window + the one before it, for self-comparison
    edge = dt.datetime.now().astimezone() - dt.timedelta(days=days)
    cur = [s for s in S2["sessions"].values() if s["times"] and min(s["times"]) >= edge]
    prev = [s for s in S2["sessions"].values() if s["times"] and min(s["times"]) < edge]
    S = scan(days)
    n_days = len({t.date() for s in cur for t in s["times"]})
    S["type"] = work_type(axis_values(cur), axis_values(prev), len(cur), n_days)
    R = summarize(S, days)
    with open(out, "w", encoding="utf-8") as f:
        f.write(render(R))
    if "--json" in a:
        with open(opt("--json", ""), "w", encoding="utf-8") as f:
            json.dump(R, f, ensure_ascii=False, indent=1)
    if days == 30 and "--no-snapshot" not in a:
        print(f"snapshot {save_snapshot(R)} -> {SNAPS}")
    if "--share" in a:
        with open(opt("--share", ""), "w", encoding="utf-8") as f:
            json.dump(share_view(R), f, ensure_ascii=False, indent=1)
    if "--tsv" in a:
        write_tsv(S, opt("--tsv", ""))
    print(f"wrote {out}: {R['sessions']} sessions, {R['prompts']} prompts, {R['active_days']} active days in {days} days")


if __name__ == "__main__":
    main()
