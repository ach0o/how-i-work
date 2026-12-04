---
name: how-i-work
description: Profile how you work from your own Claude Code session logs — when, where, what and how you ask, delegate and correct — and find a few things to try differently. Runs locally on ~/.claude/projects and writes an HTML page; the script sends nothing, and Claude reads only the counts and a few matching prompts, as in any session. Use when the user says "/how-i-work", "how i work", "내가 일하는 방식", "업무 방식 분석", "내 세션 분석해줘", or asks how they use Claude Code; also "한 해 돌아보기", "올해 돌아보기", "year in review" or `/how-i-work year`. With a saved result it first asks: see the last result, run again, look back, or talk about improving. Args: `new` or a number of days to run again, `last`, or `year [YYYY]`.
---

# how-i-work

The reader is the person who runs it, looking at their own way of working to
find what to change. The page is for them, not for sharing: it may quote their
own prompts.

## 0. Ask what they want before counting anything

A run takes minutes and about 40k tokens, so never start one just because the
skill was called. Look for a saved result first:

```bash
DATA="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/how-i-work"
ls "$DATA" 2>/dev/null; python3 -c 'import json,sys; R=json.load(open(sys.argv[1])); T=R.get("type") or {}; print(R["generated"], T.get("code"), T.get("name"))' "$DATA/latest.json" 2>/dev/null
```

- No `latest.json`: this is the first run. Go to step 1.
- The args or the user's words already say which one they want (`new`, a number
  of days, `last`, `year`, "지난 결과 보여줘", "뭐부터 고칠까"): do that one.
- Otherwise ask with one AskUserQuestion, in the user's language, with the date
  and type of the saved result in the question:

| Choice | What to do | Rescan |
|---|---|---|
| 지난 결과 보기 | `open "$DATA/latest.html"`, and give the type and the 3 improvements from `latest-findings.json` in a few lines | no |
| 새로 분석하기 | steps 1 to 4 | yes |
| 과거와 비교하기 | 2 or more monthly snapshots: "Year in review" below. Only one: compare this window with the previous one from `value` and `prev` in `latest.json`, and say that months add up with each run | no |
| 개선 방법 묻기 | read `latest.json` and `latest-findings.json`, ask which improvement to work on if unclear, and propose one concrete change; make it only after a yes | no |

If the saved result is over 30 days old, say so and recommend running again.

## 1. Count — the script does the numbers

```bash
python3 "${CLAUDE_SKILL_DIR}/profile.py" --days ${ARGS:-30} \
  --out "$SCRATCH/how-i-work.html" --json "$SCRATCH/how-i-work.json" --tsv "$SCRATCH/how-i-work.tsv"
```

`$SCRATCH` is this session's scratchpad (or any temp folder). The script reads
`~/.claude/projects/*/*.jsonl`, skips sessions started by scripts, cron or hooks
(entrypoint `sdk-*`), and fills the page with numbers and charts: when (weekday ×
hour), where (repos; worktrees count toward their repo), what (task type from
the first three prompts), how you ask (prompt length, short approvals,
corrections, interrupts), how you delegate (tools, subagents, skills, MCP,
commits, PRs). Run `--self-test` first if the script was just changed.

The page opens with a **work-style type** (v0): four axes, each a continuous
score with a letter for the side of a fixed midpoint — B/R (spell it out first ·
start short), D/H (hand over big chunks · move together step by step), X/M
(look first · make first), V/G (check before moving on · move on and fix), and a
name in the form 「OOO한 ___자」 — one per type, e.g. RHXV 「세심한 동행자」. The
midpoints come from each axis's own definition or a published figure, not from
other people's data; the hollow dot is the user's previous window, so the type
compares the user only with themselves. Below 20 sessions or 14 active days no
type is shown. The type is a snapshot of recent behaviour, not a personality,
and is never for evaluation, hiring or assignment.

How the axes read, so findings say it right: B/R is the share of the first 10
requests' text that went into the first 3 (sessions with 10+ requests; 30% means
spread evenly). X/M counts what Claude did — read/search calls against file
changes — not what the user asked; the details also show a candidate signal,
the share of the user's own requests that ask to look (check, review, a
question) rather than to make. When the two disagree, say so rather than
describing the user as X or M. The details also show the median requests per
session — a candidate axis (one long session vs one per task), recorded but not
scored; long sessions are a finding of their own, not part of B/R. Requests exclude background-task notices,
shell echoes and slash commands with no words after them.

## 2. Read the numbers, then look for evidence

Read the JSON, never the transcripts whole. Search the TSV (one row per prompt:
repo, session, local time, length, first 160 chars) with `grep`/`awk` to back
each pattern with real prompts; never print the whole TSV, cap each search with
`head -20`, so only the prompts behind a finding enter the conversation.
Patterns worth checking:

| Look at | It may mean |
|---|---|
| Corrections (`아니`, `다시`, `no`…) clustered on one kind of task | the first ask leaves out something you always add later |
| Same opening prompt in 3+ sessions | a skill or slash command candidate |
| Interrupts and very long sessions (4h+) together | no finish line; scope or split the task |
| Many short approvals (`ㄱㄱ`, `ok`) in a row | long chains you only confirm; a plan up front may save turns |
| Many denied tool runs of one kind | a permission allowlist or a hook |
| Work late at night or across many repos a day | context switching worth noticing |
| Few subagents on wide searches, or many on small edits | delegation that could shift |

One session is an observation, not a pattern. Say so if that is all there is.

## 3. Write the findings as JSON; the script lays them out

Everyone's page has the same shape, so Claude writes only the content and the
script places it. Write `$SCRATCH/findings.json`:

```json
{
  "try_first": "주제가 바뀌면 새 세션 열기",
  "cards": [
    {"kind": "improve", "from": "R", "title": "...숫자가 든 주장...", "try": "...", "evidence": "..."},
    {"kind": "improve", "from": "세션 길이", "title": "...", "try": "...", "evidence": "..."},
    {"kind": "improve", "from": "H", "title": "...", "try": "...", "evidence": "..."},
    {"kind": "keep", "from": "V", "title": "...", "try": "...", "evidence": "..."}
  ]
}
```

| Field | Rule |
|---|---|
| `try_first` | the one thing to try first, a noun phrase (it is followed by 「입니다」), 30 characters or fewer |
| `cards` | exactly 3 `improve` and 1 `keep`, strongest improvement first |
| `from` | a type letter (B R D H X M V G: shown as 「R의 대가」 or 「V의 강점」) or a short topic such as 「세션 길이」 |
| `title` | the pattern as a claim with its number, 50 characters or fewer |
| `try` | one concrete change: a habit, a CLAUDE.md line, a skill, a hook or a permission; 100 characters or fewer |
| `evidence` | numbers from the JSON plus at most one short quote of the user's own prompt; 400 characters or fewer |

Then render:

```bash
python3 "${CLAUDE_SKILL_DIR}/profile.py" --from "$SCRATCH/how-i-work.json" \
  --findings "$SCRATCH/findings.json" --out "$SCRATCH/how-i-work.html"
```

When it renders, save it as the last result for step 0 (never the TSV, which
holds the prompts):

```bash
DATA="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/how-i-work"; mkdir -p "$DATA"
cp "$SCRATCH/how-i-work.html" "$DATA/latest.html"
cp "$SCRATCH/how-i-work.json" "$DATA/latest.json"
cp "$SCRATCH/findings.json" "$DATA/latest-findings.json"
```

The script writes the TL;DR sentence itself from the type (balanced axes are
named as balanced) and appends 「먼저 해 볼 것은 {try_first}입니다」. If the JSON
does not fit the template, the script lists what is wrong; fix the JSON and run
it again. Do not edit the HTML by hand.

Write in the user's language. Quotes stay short (under 15 words), and never
contain secrets, tokens, customer names or personal data — paraphrase instead.
A habit that works is the `keep` card, so it is kept, not "fixed". Tie cards to
the type where they fit: a blind spot is the cost of a strength, so put its
letter in `from`. A balanced axis is not a letter; use a topic instead.

If the writing-for-readers(-team) skill is installed, run its pass on the card
text before rendering.

## Year in review — when the args start with `year`

Every 30-day run saves a numbers-only snapshot to `~/.claude/how-i-work/YYYY-MM.json`
(the month most of the window falls in; a later run that month overwrites it).
Claude Code deletes session logs after 30 days by default, so these snapshots
are the only way to look back further. For a year in review:

```bash
python3 "${CLAUDE_SKILL_DIR}/profile.py" --year ${YEAR:-$(date +%Y)} --out "$SCRATCH/how-i-work-year.html"
```

Then write `findings.json` the same way from the snapshots alone (there are no
prompts to quote): exactly 2 `improve` cards on what changed across the year and
1 `keep` card, and render with `--year ${YEAR} --findings "$SCRATCH/findings.json"`.
The script writes the TL;DR (most frequent type, the axis that moved most).
Months with no snapshot are gaps, not zeros. If there is no snapshot for the
year, tell the user that one is saved each time they run the 30-day profile,
and run it now to save this month's.

## 4. Hand over

Open `$DATA/latest.html` for the user (`open` on macOS) and give its path. Do not upload,
publish or share it; if the user wants to share, offer a copy with the quotes
and repo names removed. If the user wants numbers for a team dashboard, run the
script again with `--share "$SCRATCH/how-i-work-share.json"`: numbers and the
type only (schema `how-i-work/2`), no repo, skill, server or agent names, no
prompt text. Show the user the file before they send it anywhere; the script
never sends it. Never edit CLAUDE.md, settings or skills from a finding
without a yes.
