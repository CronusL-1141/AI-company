#!/usr/bin/env python3
"""打印供维护者执行的会话拉起验收步骤。"""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from aiteam.paths import api_url_for  # noqa: E402

L0 = r"""
L0-1 两个宿主的信任确认与第一轮
准备两个可登录的测试账号目录，以及两者都还没信任过的项目目录。将账号路径填入 CODEX_TEST_HOME 和
CLAUDE_TEST_HOME。在测试 Codex 账号的 hooks.json 里，给 SessionStart 和 UserPromptSubmit 各加一个
command hook，命令为 python3 加下方观察脚本的绝对路径，按宿主流程授信该 hook。脚本仅留事件名、会话 id 和标记。

cat > "$ACCEPT_DIR/observe_launch.py" <<'PY_HOOK'
import json
import os
import sys
from pathlib import Path

event = json.load(sys.stdin)
with Path(__file__).with_suffix(".jsonl").open("a", encoding="utf-8") as log:
    print(json.dumps({
        "event": event.get("hook_event_name"),
        "session_id": event.get("session_id"),
        "launch_id": os.environ.get("AITEAM_LAUNCH_ID"),
    }), file=log)
PY_HOOK

    cd -- "$PROJECT_DIR"
    MARKER="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    CODEX_HOME="$CODEX_TEST_HOME" AITEAM_LAUNCH_ID="$MARKER" codex --no-daemon "$FIRST_PROMPT"
    CC_SESSION="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    CLAUDE_CONFIG_DIR="$CLAUDE_TEST_HOME" claude --session-id "$CC_SESSION" "$FIRST_PROMPT"

分别留存等待画面、亲手确认时刻、第一条用户输入和首轮开始时刻。期望都在确认后才开始首轮，Claude Code
实际会话 id 等于 CC_SESSION。用 observe_launch.jsonl 核对同一 Codex 线程的第一轮 hook 带回 MARKER。

L0-2 Orca 的 zsh、bash 包装和完整参数
准备 Orca 已登记的项目。这几条直接敲进 Orca 的探针所用路径需避开单引号、反斜杠与换行。
分别用登录 shell 为 zsh 和 bash 的测试图形会话运行下列命令，各宿主各开一次。

    printf '%s\n%s\n\n' "$FIRST_PROMPT" '引号 " 和 '"'"'、反引号 ` 与 $(printf literal)，请按字面接收。' \
      > "$ACCEPT_DIR/first-prompt.txt"
    ORCA_SELECTOR="path:$PROJECT_DIR"
    MARKER="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    READ_FIRST="aiteam_launch_prompt=\$(/bin/cat -- '$ACCEPT_DIR/first-prompt.txt' && printf '.')"
    CODEX_LINE="($READ_FIRST && AITEAM_LAUNCH_ID='$MARKER' codex \"\${aiteam_launch_prompt%.}\")"
    orca terminal create --worktree "$ORCA_SELECTOR" --title "Launch L0-2 Codex" --command "$CODEX_LINE" --json
    CC_SESSION="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    CLAUDE_LINE="($READ_FIRST && claude --session-id '$CC_SESSION' \"\${aiteam_launch_prompt%.}\")"
    orca terminal create --worktree "$ORCA_SELECTOR" --title "Launch L0-2 Claude" --command "$CLAUDE_LINE" --json

分别保存标签 id、面板键与第一条用户输入。下面的 HOST_PID 指实际宿主进程。
    ps -ww -p "$HOST_PID" -o command=
    orca agent list --json

期望 Orca 识别对应宿主、Codex 参数有注入的 ORCA_* 身份，首条输入逐字等于 first-prompt.txt，包括结尾两个换行。
引号、反引号和 $() 保持字面内容，多行正文作为一个参数到达宿主。

L0-3 Orca 状态、登记目录和子目录选择器
先完整退出 Orca，将 STATE 设为 stopped，执行前两行。重开 Orca 后改用 STATE=running 重复，再读登记列表。
    orca status --json > "$ACCEPT_DIR/orca-$STATE.json" 2> "$ACCEPT_DIR/orca-$STATE.stderr"
    printf '%s\n' "$?" > "$ACCEPT_DIR/orca-$STATE.exit"
    orca repo list --json > "$ACCEPT_DIR/orca-repos.json"

在已登记项目中选一个已有子目录，将绝对路径填入 CHILD_DIR。ORCA_SELECTOR 用列表中的登记项目根路径。
    orca terminal create --worktree "$ORCA_SELECTOR" --title "Launch L0-3" \
      --command "cd -- '$CHILD_DIR' && pwd -P" --json

期望标签归在登记项目下，pwd -P 等于子目录。保留 status 的两套输出与退出码、result.app.running、
result.runtime.reachable、repo list 的路径字段、所用选择器及窗口证据。

L0-4 Terminal 冷启动与后台打开 .command
在另一种终端应用中运行。每次打开前完整退出 Terminal，两次分别记录退出码、窗口数和前台应用。
    printf '%s\n' '#!/bin/sh' 'printf "Launch L0-4 marker\n"' > "$ACCEPT_DIR/check.command"
    chmod 700 "$ACCEPT_DIR/check.command"
    open -a Terminal "$ACCEPT_DIR/check.command"
    printf 'exit=%s\n' "$?"
    open -g -a Terminal "$ACCEPT_DIR/check.command"
    printf 'exit=%s\n' "$?"

期望两种方式都执行 .command，-g 保持原应用在前台。记录带标记的窗口与额外空窗口各有几个。

L0-5 终端 Codex 标记与旧版本
在普通终端复用 L0-1 的观察 hook 与账号，生成新的标记。
    cd -- "$PROJECT_DIR"
    MARKER="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    CODEX_HOME="$CODEX_TEST_HOME" AITEAM_LAUNCH_ID="$MARKER" codex --no-daemon "$FIRST_PROMPT"
    tail -n 10 "$ACCEPT_DIR/observe_launch.jsonl"

把 OLD_CODEX 填为较旧的测试二进制路径，记录该版帮助、带参数的退出码与错误，再观察省去参数的行为。
    "$OLD_CODEX" --help
    CODEX_HOME="$CODEX_TEST_HOME" AITEAM_LAUNCH_ID="$MARKER" "$OLD_CODEX" --no-daemon "$FIRST_PROMPT"
    printf 'exit=%s\n' "$?"
    CODEX_HOME="$CODEX_TEST_HOME" AITEAM_LAUNCH_ID="$MARKER" "$OLD_CODEX" "$FIRST_PROMPT"

期望当前版本的 hook 带回 MARKER。旧版分别留存参数识别、会话能否开始与标记是否到达的证据。
没有旧版实物时把旧版项记为未验。

L0-6 只用白名单环境访问 Orca
在图形登录用户下打开 Orca，填 ORCA_BIN 为 Orca CLI 的绝对路径，ORCA_SELECTOR 为 L0-3 验证的选择器。
    orca_clean() {
      env -i HOME="$HOME" USER="$USER" LOGNAME="$LOGNAME" SHELL="$SHELL" \
        PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin" \
        LANG="${LANG:-en_US.UTF-8}" TMPDIR="${TMPDIR:-/tmp}" "$ORCA_BIN" "$@"
    }
    orca_clean status --json
    orca_clean repo list --json
    orca_clean terminal create --worktree "$ORCA_SELECTOR" --title "Launch L0-6" --command "pwd -P" --json

保留三条命令的退出码和回包。期望应用可达、登记目录可查、标签归属该项目，且返回有效标签 id。
"""

API_COMMANDS = r"""
在专用测试登录用户下定义下列函数。API 使用该轮的隔离数据目录和回环端口，启动前显式设置 AITEAM_DATA_DIR。
API 命令前台运行，在另一个验收终端调用接口，两处使用同一 API_PORT。启动 Orca 和 Terminal 前，在测试
图形登录环境执行下面两行，使新开窗口里的 hook 也能找到验收实例。全部结束后对这两个变量执行 launchctl unsetenv。
    launchctl setenv AITEAM_API_URL "$API_URL"
    launchctl setenv AITEAM_DATA_DIR "$AITEAM_DATA_DIR"

    start_accept_api() {
      python3 -m aiteam.cli.app up --api-port "$API_PORT"
    }
    api() { curl --noproxy '*' --fail-with-body -sS "$@"; }
    record() { api "$API_URL/api/session-launches/$1"; }
    launch() {
      python3 -c '
import json, sys
prompt, host, cwd, where, *account = sys.argv[1:]
body = dict(host=host, cwd=cwd, where=where, prompt=prompt)
if account:
    body["account_dir"] = account[0]
print(json.dumps(body))
' "$FIRST_PROMPT" "$@" |
        api -H 'Content-Type: application/json' --data-binary @- "$API_URL/api/session-launches"
    }
    register_project() {
      python3 -c 'import json,sys; print(json.dumps(dict(name=sys.argv[1], root_path=sys.argv[2])))' "$1" "$2" |
        api -H 'Content-Type: application/json' --data-binary @- "$API_URL/api/projects"
    }

启动验收 API 后读取 api "$API_URL/api/health"。新数据目录用 register_project "Launch Acceptance"
"$PROJECT_DIR" 登记测试项目，已有项目用 api "$API_URL/api/projects" 查询。把项目 id 记为 PROJECT_ID。
每次 launch 后保存响应并将该次 id 填入 LAUNCH_ID，然后用 record "$LAUNCH_ID" 独立查询。
"""

REAL_SESSIONS = r"""
B1 Orca + Codex
Orca 运行且已登记 PROJECT_DIR。
    launch codex "$PROJECT_DIR" orca
    record "$LAUNCH_ID"
    ps -ww -p "$HOST_PID" -o command=
    api "$API_URL/api/channels/identities?project_id=$PROJECT_ID"

留存 Orca 标签 id、窗口所在项目、宿主 PID 和首轮起始时刻。期望标签归在该项目，进程参数带 Orca 注入的
ORCA_* 身份，第一轮带来源行和 FIRST_PROMPT，记录转 arrived。保存花名册带基础名和拉起来源的一行供 B6 用。

B2 Orca + Claude Code
    launch claude_code "$PROJECT_DIR" orca
    record "$LAUNCH_ID"

留存 API 预先分配的 session_id 与 Claude Code 的实际会话 id（例如 /status 或进程参数）。
期望两处 id 相等，标签归在同一个项目，第一轮收到原文，记录转 arrived。

B3 Terminal + 两个宿主
完整退出 Orca。用具备只读权限的终端记录用户与系统 TCC 授权。
    tcc_snapshot() {
      sqlite3 -readonly -csv "$HOME/Library/Application Support/com.apple.TCC/TCC.db" \
        'SELECT service,client,client_type,auth_value,indirect_object_identifier FROM access ORDER BY 1,2,3,4,5' &&
      sqlite3 -readonly -csv "/Library/Application Support/com.apple.TCC/TCC.db" \
        'SELECT service,client,client_type,auth_value,indirect_object_identifier FROM access ORDER BY 1,2,3,4,5'
    }
    tcc_snapshot > "$ACCEPT_DIR/B3-tcc-before.csv"
    launch codex "$PROJECT_DIR" auto
    launch claude_code "$PROJECT_DIR" auto

两个窗口都开始首轮后，读取各自记录，再取一次快照。
    tcc_snapshot > "$ACCEPT_DIR/B3-tcc-after.csv"
    diff -u "$ACCEPT_DIR/B3-tcc-before.csv" "$ACCEPT_DIR/B3-tcc-after.csv"

期望各有一个 Terminal 窗口，实际方式 terminal，记录转 arrived。两次快照成功且无新增授权行，无自动化授权弹窗。
无权读取时保留错误，把授权库一项记为未验。

B4 信任确认
填 UNTRUSTED_DIR 为该账号还没信任过的已登记项目目录，TEST_ACCOUNT_DIR 为该宿主的测试账号目录。
维护者按宿主与版本定位该测试账号的信任文件 TRUST_FILE，拉起前与等待确认时各取一次散列。
    trust_snapshot() {
      if [ -f "$TRUST_FILE" ]; then shasum -a 256 "$TRUST_FILE"; else printf 'absent\n'; fi
    }
    trust_snapshot > "$ACCEPT_DIR/B4-trust-before.txt"
    launch codex "$UNTRUSTED_DIR" auto "$TEST_ACCOUNT_DIR"
    record "$LAUNCH_ID"
    trust_snapshot > "$ACCEPT_DIR/B4-trust-waiting.txt"
    diff -u "$ACCEPT_DIR/B4-trust-before.txt" "$ACCEPT_DIR/B4-trust-waiting.txt"

在信任页停住时保存窗口、记录与信任文件散列。期望记录是 opened，详情提示回宿主窗口确认。
等待时的宿主信任文件与启动前一致。维护者亲手确认后，首轮开始，记录转 arrived。
另存本轮散列，再用 claude_code 和该宿主的未信任目录及账号重复，区分确认后宿主自行写入的信任记录。

B5 目录没登记进 Orca
重开 Orca。填 OS_ONLY_DIR 为 AI Team OS 已登记、且不属于任一 Orca 登记项目的目录。
    orca repo list --json
    launch codex "$OS_ONLY_DIR" auto
    record "$LAUNCH_ID"
    launch codex "$OS_ONLY_DIR" orca

期望 auto 改到 Terminal，结果写明 Orca 正运行但目录未登记。显式 orca 返回 orca_dir_unregistered，
提示添加项目或改用终端，此次窗口数无变化。保存 Orca 列表及两次结果。

B6 拉起后点名
由发起方执行 channel_who(project_id=PROJECT_ID)，确认目标来自本次拉起，且在场、已空闲。
把下列占位换成该次项目和花名册里的值，由维护者在发起会话执行 MCP 调用。
    channel_send(channel="project:<项目 id>", message="拉起验收 B6，请回复收到。",
                 sender="<发起方基础名>", mentions=["<目标基础名>"], project_id="<项目 id>")

保存消息回执及目标会话收到点名并开始一轮的画面或日志，按两方基础名和时刻核对。

B7 API 故障注入
在专用验收 API 上，按 B4 重新拉起一个仍停在信任确认的窗口。确认 API_PID 是前台运行的那个验收进程，
且没有进程管理器自动重拉。维护者保存 opened 记录，终止此 API 后，以原数据目录和端口重启。
    record "$LAUNCH_ID"
    ps -p "$API_PID" -o pid=,command=
    kill -KILL "$API_PID"
    start_accept_api

从验收请求终端检查 health，再查原记录。此时维护者亲手确认原窗口，再次查询同一 id。
    api "$API_URL/api/health"
    record "$LAUNCH_ID"

期望重启后原 id、开窗时刻和请求内容都在，窗口仍等信任，确认后同一记录转 arrived 并绑定原会话。
保留杀前、重启后、报到后三次记录。

B8 API 的继承环境与新会话账号
停掉验收 API，从带 Orca 环境的测试会话，以同一数据目录和端口重启。API_CODEX_HOME、API_CLAUDE_HOME
为与目标不同的测试账号目录，CODEX_TEST_HOME、CLAUDE_TEST_HOME 是要传给宿主的账号目录。
    ORCA_TERMINAL_HANDLE=accept-api-handle ORCA_PANEL_KEY=accept-api-panel \
      CODEX_HOME="$API_CODEX_HOME" CLAUDE_CONFIG_DIR="$API_CLAUDE_HOME" start_accept_api

在验收请求终端操作，保存实际账号、窗口归属及记录。
    launch codex "$PROJECT_DIR" auto "$CODEX_TEST_HOME"
    launch claude_code "$PROJECT_DIR" auto "$CLAUDE_TEST_HOME"

省去账号再各运行一次。期望显式指定的账号生效，缺省时使用对应登录 shell 或 Orca 当前账号。
两种情况下都使用新窗口的 Orca 面板身份或 Terminal 环境，API 的面板键、句柄和账号目录未混入，记录转 arrived。
"""

LIFECYCLE = r"""
C1 新装与第一次拉起
在专用测试登录用户或测试机执行。记录冻结的候选提交及上一发布 tag，先验收通用安装链。
    CANDIDATE="$(git -C "$REPO_DIR" rev-parse HEAD)"
    PREVIOUS="$(git -C "$REPO_DIR" describe --tags --abbrev=0 "$CANDIDATE^")"
    python3 "$REPO_DIR/scripts/check_install_lifecycle.py" --ref "$CANDIDATE" --old "$PREVIOUS"

核对 PREVIOUS 是上一发布版 tag。下面使用各自独立的数据、宿主配置和 Python user site，
准备两个测试宿主在相应配置目录的登录。
    lifecycle_env() {
      export AITEAM_DATA_DIR="$ACCEPT_DIR/$1/os" CODEX_HOME="$ACCEPT_DIR/$1/codex"
      export CLAUDE_CONFIG_DIR="$ACCEPT_DIR/$1/claude" PYTHONUSERBASE="$ACCEPT_DIR/$1/python-user" PIP_USER=1
      export PATH="$PYTHONUSERBASE/bin:$PATH"
      unset AITEAM_DB_PATH PYTHONPATH PYTHONNOUSERSITE
      mkdir -p "$AITEAM_DATA_DIR" "$CODEX_HOME" "$CLAUDE_CONFIG_DIR"
    }
    lifecycle_env fresh
    git clone --no-hardlinks "$REPO_DIR" "$ACCEPT_DIR/fresh/repo"
    cd -- "$ACCEPT_DIR/fresh/repo"
    git switch --detach "$CANDIDATE"
    python3 install.py --config-dir "$CLAUDE_CONFIG_DIR"
    python3 scripts/codex_adapter.py install --codex-home "$CODEX_HOME" --api-url "$API_URL" --dry-run

核对预览落点在 fresh，再安装、装机对账和启动 API。
    python3 scripts/codex_adapter.py install --codex-home "$CODEX_HOME" --api-url "$API_URL"
    python3 scripts/check_codex_installed_hooks.py --codex-home "$CODEX_HOME"
    start_accept_api

在请求终端核对。
    api "$API_URL/api/health"
    api "$API_URL/api/session-launches"
    api "$API_URL/api/settings/session-launch"

期望记录表为空、开关缺省开、MCP 工具可见。登记测试项目后，macOS 两宿主各拉一次并核对 arrived。
    launch codex "$PROJECT_DIR" terminal "$CODEX_HOME"
    launch claude_code "$PROJECT_DIR" terminal "$CLAUDE_CONFIG_DIR"

终端可用，Orca 运行且已登记时 auto 优先 Orca。Linux 验证返回手动命令，Windows 验证 platform_unsupported。
留存受测平台、运行版本、安装检查结果与拉起 id。

C2 从上一发布版升级，Codex 适配器前后各拉一次
停 C1 的 API。在验收终端使用 upgrade 环境，重开图形宿主前按前文用 launchctl 设置本轮数据目录。
Git 上游只在临时目录。
    lifecycle_env upgrade
    git clone --bare --no-hardlinks "$REPO_DIR" "$ACCEPT_DIR/release-origin.git"
    git -C "$ACCEPT_DIR/release-origin.git" branch release-accept "$CANDIDATE"
    git clone --branch release-accept "$ACCEPT_DIR/release-origin.git" "$ACCEPT_DIR/upgrade/repo"
    cd -- "$ACCEPT_DIR/upgrade/repo"
    git reset --keep "$PREVIOUS"
    python3 install.py --config-dir "$CLAUDE_CONFIG_DIR"
    python3 scripts/codex_adapter.py install --codex-home "$CODEX_HOME" --api-url "$API_URL" --dry-run

核对落点在 upgrade，再装旧版适配器和启动旧 API。
    python3 scripts/codex_adapter.py install --codex-home "$CODEX_HOME" --api-url "$API_URL"
    start_accept_api

登记测试项目，留存旧 API 版本、hook 注册面、Codex 已装副本版本和 MCP 工具列表。停旧 API，保留旧适配器，
由上一发布版自带的更新器拉取候选，再启动同一数据目录。
    python3 install.py --update --config-dir "$CLAUDE_CONFIG_DIR"
    git rev-parse HEAD
    start_accept_api

重启宿主会话使 MCP 重连，核对 session_launch 与一次性升级提示。表和路由应随 API 启动一起生效。
    api "$API_URL/api/health"
    api "$API_URL/api/session-launches"
    launch claude_code "$PROJECT_DIR" terminal "$CLAUDE_CONFIG_DIR"
    launch codex "$PROJECT_DIR" terminal "$CODEX_HOME"

留存单次开窗、首轮与记录证据。此时 Claude Code 转 arrived，Codex 开窗和在场照常，记录停在 opened。
    python3 scripts/codex_adapter.py update --codex-home "$CODEX_HOME" --dry-run

核对预览落点在 upgrade、API 地址与数据目录对应，再更新副本，重复 Codex 拉起。
    python3 scripts/codex_adapter.py update --codex-home "$CODEX_HOME"
    python3 scripts/check_codex_installed_hooks.py --codex-home "$CODEX_HOME"
    launch codex "$PROJECT_DIR" terminal "$CODEX_HOME"

留存前后两个拉起 id、状态和花名册行。期望更新后新会话转 arrived，hook 注册面一致，无需重新授信。
保存其中一条已 arrived 的记录与窗口供 C3 使用。

C3 回退并再次升级
保留 upgrade 的数据目录、设置文件里的拉起开关键与正在运行的测试窗口。先保存记录表与已有记录。
    launch_table_snapshot() {
      sqlite3 -readonly "$AITEAM_DATA_DIR/aiteam.db" ".schema session_launches" &&
      sqlite3 -readonly "$AITEAM_DATA_DIR/aiteam.db" "SELECT id,status,session_id FROM session_launches ORDER BY id;"
    }
    launch_table_snapshot > "$ACCEPT_DIR/C3-before.txt"

停止 API，在临时 clone 内回切并重装上一版。
    git switch --detach "$PREVIOUS"
    python3 install.py --package
    python3 install.py --update --offline --config-dir "$CLAUDE_CONFIG_DIR"
    start_accept_api

核对上一版 API 版本、拉起路由不可用、设置的新键被忽略、已开的宿主窗口仍可继续对话。
新版 Codex 适配器带标记的上报应被旧 API 正常接收，旧 API 忽略该字段。启动文件残留无功能影响。
    api "$API_URL/api/health"
    api -i "$API_URL/api/session-launches"
    launch_table_snapshot > "$ACCEPT_DIR/C3-rollback.txt"
    diff -u "$ACCEPT_DIR/C3-before.txt" "$ACCEPT_DIR/C3-rollback.txt"

对照回退前后的表定义与记录。再停 API、回切候选版并启动。
    git switch release-accept
    python3 install.py --package
    python3 install.py --update --offline --config-dir "$CLAUDE_CONFIG_DIR"
    start_accept_api

在验收请求终端核对版本以及 C2 保存的 LAUNCH_ID。
    api "$API_URL/api/health"
    record "$LAUNCH_ID"

期望相同的 id、状态和会话绑定均可重查。留存新装、升级前后及回退再升级的提交、API 版本、
MCP 工具、装机检查和真实窗口记录。
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--section", choices=("all", "l0", "b", "c"), default="all", help="只打印指定阶段")
    parser.add_argument("--project-dir", type=Path, default=Path.cwd(), help="登记的测试项目目录")
    parser.add_argument("--temp-dir", type=Path, help="验收证据目录，省略时打印 mktemp 命令")
    parser.add_argument("--port", type=int, default=8765, help="验收 API 的回环端口，缺省 8765")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1 至 65535 之间")

    print("会话拉起验收手册。运行本脚本只打印，由维护者逐项执行并留存证据。")
    print("umask 077")
    print(f"PROJECT_DIR={shlex.quote(str(args.project_dir.expanduser().absolute()))}")
    print(f"REPO_DIR={shlex.quote(str(ROOT))}")
    if args.temp_dir is None:
        print('ACCEPT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aiteam-launch-accept.XXXXXX")"')
    else:
        print(f"ACCEPT_DIR={shlex.quote(str(args.temp_dir.expanduser().absolute()))}")
        print('mkdir -p -- "$ACCEPT_DIR"')
    print("FIRST_PROMPT='请只回复「拉起验收通过」。'")

    if args.section in ("all", "l0"):
        print(L0)
    if args.section in ("all", "b", "c"):
        print(f"\nAPI_PORT={args.port}")
        print(f"export AITEAM_API_URL={shlex.quote(api_url_for(args.port))}")
        print('API_URL="$AITEAM_API_URL"')
        print(API_COMMANDS)
    if args.section in ("all", "b"):
        print(REAL_SESSIONS)
    if args.section in ("all", "c"):
        print(LIFECYCLE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
