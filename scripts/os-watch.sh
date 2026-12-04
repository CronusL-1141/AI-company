#!/usr/bin/env bash
# scripts/os-watch.sh — 会话作用域事件 watcher（哑轮询器）。唤醒体系 v2，见
# docs/wake-loop-v2-design.md §7。
#
# 用法: bash scripts/os-watch.sh <session_id> [team_id] [reader]
#   （由 Leader 在 ACTIVE 态用 run_in_background 起，不要前台 &）
#   环境变量: OS_WATCH_PROJECT=<项目 id> 显式指定项目；OS_WATCH_SIGNALS 见下文；
#   OS_WATCH_POLL / OS_WATCH_MAX 等调参项见各自定义处
#
# 语义:
#   - 轮询 GET /api/wake/actionable（bash 零 SQL，判据集中在 API）
#   - 良性信号自吸收（agent 还在跑/run 未终态 → 继续睡）
#   - actionable（有 agent 收工/run 终态/新 memo/信道有人点名你）才退出，依赖
#     harness"后台任务退出即重新调起模型"唤醒 Leader（batch0 实测机制存在）
#   - reader 给了才把信道点名算作唤醒信号。它是角色标识（leader-cc / leader-codex），
#     不是 session_id。这一项让"对端发消息时把你叫醒"成立——没有它，消息要躺到
#     下次有人跟你说话才被看见（实测躺过半小时）
#   - 项目：点名、memo、简报按项目统计。OS_WATCH_PROJECT 给了就用它，否则启动时按
#     当前目录问 /api/context/resolve；都没有时服务端再按 team、session 找。仍找不到，
#     响应带 warning：还有信号能守就打印一次 WARNING、此后每轮记 STATUS degraded；
#     所请求的信号全都依赖项目（如 OS_WATCH_SIGNALS=mentions）就以 5 退出，不空等
#   - 会话作用域（父进程消亡即自判孤儿退出），另有 12h 硬超时兜底（OS_WATCH_MAX），绝非常驻件
#   - 运行期维护 wake-state/<sid>.armed（供 turn-end guard 判"watcher 已武装"），
#     退出即清除（trap）——guard 与 watcher 各占独立文件，无读改写竞态
#
# 退出码: 0=actionable命中 / 2=API不可达 / 3=硬超时 / 4=会话已消亡（孤儿）/
#         5=所请求的信号全都依赖项目，而项目解析不出（永远等不到唤醒）
set -uo pipefail

SID="${1:?usage: os-watch.sh <session_id> [team_id] [reader]}"
TID="${2:-}"
RDR="${3:-}"
POLL="${OS_WATCH_POLL:-8}"             # 轮询间隔秒
# 存活上限从 1h 提到 12h（2026-09-08）。原来那个小时限是拿时间当"孤儿"的代理指标，
# 代价却压在功能可靠性上：Leader 每小时都得记得重新武装，忘一次就等于这个功能没装
# （实测忘过一次，是维护者发现的）。而实测占用是 CPU 0.0% / 常驻约 3MB / 450 次本地
# 环回请求每小时——为这点开销牺牲"消息有人管"不划算。
# 孤儿改由下面的 PPID 检测直接判定，比时间精确；这一项退居最后兜底。
MAX_LIFETIME="${OS_WATCH_MAX:-43200}"
# 探测失败分两类判定，因为"忙"和"死"的正确反应相反：
#   连接被拒(curl 7)  = 服务真的没了 → 快报，别让故障闷着
#   超时(curl 28)     = 服务在忙     → 继续守，这正是最需要守望的时候
# 实测三次同型故障：本机跑全量测试、gh 上传发布正文时，3 秒预算够不着一次正常响应，
# 旧逻辑当场判"不可达"离岗。curl 早就把两者分开了，脚本跟着分开即可。
MAX_FAILS="${OS_WATCH_MAX_FAILS:-3}"          # 连接被拒几次判服务没了
MAX_BUSY="${OS_WATCH_MAX_BUSY:-40}"           # 超时几次才放弃（默认约 5 分钟 @8s）
CURL_TIMEOUT="${OS_WATCH_CURL_TIMEOUT:-8}"    # 单次请求预算，与轮询间隔同量级
FAILS=0
BUSY=0
# 启动时的父进程。会话消亡后本进程会被 PID 1 收养，这是"我成孤儿了"的直接证据，
# 不必靠时间去猜。会话作用域的承诺由它兑现——这也是本脚本仍不算常驻件的依据。
START_PPID="$PPID"

# OS 数据目录与 API 地址只由一处解析（src/aiteam/hooks/hook_core.py 的路径段，I30、I30b）：
# turn-end guard 读 armed 文件用的是同一个解析，两边各算各的就会出现"武装了却看不见"。
# 地址按 AITEAM_API_URL、端口文件、默认端口的顺序取，与各 hook 相同。
# 找不到数据目录时服务起不来，按 API 不可达处理（退出码 2）；绝不在别处新建。
HOOK_CORE="$(cd "$(dirname "$0")/.." && pwd)/src/aiteam/hooks/hook_core.py"
CORE_OUT="$(python3 -c 'import importlib.util,sys
s = importlib.util.spec_from_file_location("hook_core", sys.argv[1])
m = importlib.util.module_from_spec(s)
s.loader.exec_module(m)
print(m.os_data_dir())
print(m._get_api_url())' "$HOOK_CORE" 2>/dev/null)"
DATA_DIR="$(printf '%s\n' "$CORE_OUT" | sed -n 1p)"
BASE="$(printf '%s\n' "$CORE_OUT" | sed -n 2p)"
if [ -z "$DATA_DIR" ]; then
  echo "WATCHER_API_UNREACHABLE data directory not found (python3 -m aiteam.paths --locate)"
  exit 2
fi
STATE_DIR="$DATA_DIR/wake-state"
SAFE_SID="$(printf '%s' "$SID" | tr -c 'A-Za-z0-9._-' '_')"
ARMED_FILE="$STATE_DIR/${SAFE_SID}.armed"
mkdir -p "$STATE_DIR"

# 时间口径: UTC，且**带 +00:00 偏移**——全库统一 UTC 后水位串自描述，两端不再靠
# 各自的约定对齐。首个 SINCE 由本脚本生成，此后一律沿用 API 回传的 watermark。
SINCE="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"

cleanup() { rm -f "$ARMED_FILE"; }
# EXIT 只清理；INT/TERM 清理并退出（否则 trap 后循环会继续，进程不随信号消亡）。
trap cleanup EXIT
trap 'cleanup; exit 143' INT TERM

# 心跳武装标记 = now + 2*poll（睡眠间隔内不过期；watcher 意外死亡则 ~2*poll 后自动失效）
arm() { echo "$(( $(date +%s) + 2 * POLL ))" > "$ARMED_FILE"; }

# 只认哪几类信号（逗号分隔 agents/runs/memos/mentions），缺省全要。
# 存在的理由：两个 harness 共用一个项目后，对端子 agent 的每条进展 memo 都会把本
# 会话唤醒，而 watcher 一退出就清掉武装标记——于是"对端越忙，我越容易在它真正找我
# 的那一刻是聋的"，失效方向与本功能的意图正好相反。等对端回话时用
# OS_WATCH_SIGNALS=mentions 起，只有点名你的信道消息才叫醒你。
SIGNALS="${OS_WATCH_SIGNALS:-}"

# API 回的 JSON 只取几个简单字段（值里没有引号与反斜杠）。用 here-string 而非管道：
# pipefail 下 grep -q 提前退出会让写端吃 SIGPIPE，把"命中"翻成失败。
json_str() { sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" <<< "$2"; }
json_true() { grep -q "\"$1\"[[:space:]]*:[[:space:]]*true" <<< "$2"; }

# 项目归属。点名、memo、简报都按项目统计，不带项目时服务端只会从 team 反查；没给 team
# 的 watcher（等对端回话的标准用法）因此三类信号恒为 0，对端点名了 25 分钟它一直报
# benign（任务 20e574a2）。显式给的优先，否则按当前目录解析：会话在哪个项目目录里干活，
# watcher 就在哪里被起。解析不出就不带，交给服务端按 team、session 兜底。
PROJECT="${OS_WATCH_PROJECT:-}"
if [ -z "$PROJECT" ]; then
  RESOLVE_BODY="$(python3 -c 'import json, sys; print(json.dumps({"cwd": sys.argv[1]}))' "$PWD")"
  PROJECT="$(json_str project_id "$(curl -fsS --max-time "$CURL_TIMEOUT" -X POST \
      -H 'Content-Type: application/json' --data-binary "$RESOLVE_BODY" \
      "${BASE}/api/context/resolve" 2>/dev/null)")"
fi
PROJECT_HINT="（os-watch：在项目目录里起，或设 OS_WATCH_PROJECT=<项目 id>）"
LAST_WARNING=""

QS="session_id=${SID}"
[ -n "$TID" ] && QS="${QS}&team_id=${TID}"
[ -n "$RDR" ] && QS="${QS}&reader=${RDR}"
[ -n "$SIGNALS" ] && QS="${QS}&signals=${SIGNALS}"
[ -n "$PROJECT" ] && QS="${QS}&project_id=${PROJECT}"

# 存活从守望开始算，启动阶段（解析数据目录与项目）不占寿命；SINCE 反而要取在启动之前，
# 启动期间到达的事件才不漏。
START="$(date +%s)"

# query string 里 '+' 是空格的编码。时间戳的 "+00:00" 不编码就会在服务端变成空格、
# 解析失败、退化成"不设下界"——于是每一轮都判 actionable，watcher 一起来就退出。
# 这条静默失效实测过：since 声称 2 秒前，API 却回报 1513 条新 memo。
enc_since() { printf '%s' "${1//+/%2B}"; }

while :; do
  arm
  # 孤儿检测优先于时间：父进程没了说明会话已消亡，继续守望没有意义，也没人能被唤醒。
  NOW_PPID="$(ps -o ppid= -p $$ 2>/dev/null | tr -d ' ')"
  if [ -n "$NOW_PPID" ] && [ "$NOW_PPID" != "$START_PPID" ] && [ "$NOW_PPID" = "1" ]; then
    echo "WATCHER_ORPHANED 父进程已退出（会话消亡），停止守望"
    exit 4
  fi
  if (( $(date +%s) - START >= MAX_LIFETIME )); then
    echo "WATCHER_TIMEOUT 达最大存活 ${MAX_LIFETIME}s，退出请 Leader 复核是否仍有活在飞"
    exit 3
  fi
  RESP="$(curl -fsS --max-time "$CURL_TIMEOUT" \
      "${BASE}/api/wake/actionable?${QS}&since=$(enc_since "$SINCE")" 2>/dev/null)"
  CURL_RC=$?
  if (( CURL_RC != 0 )); then
    # curl 28 = 超时。服务在忙不等于服务没了，而机器忙的时候恰恰最需要有人守着。
    # 这里宽容得多：默认 40 次（约 5 分钟 @8s），够扛完一次全量测试或一次发布上传。
    if (( CURL_RC == 28 )); then
      BUSY=$((BUSY + 1))
      if (( BUSY >= MAX_BUSY )); then
        echo "WATCHER_API_UNREACHABLE 连续 ${BUSY} 次请求超时（服务持续无响应），退出交由 /loop 兜底"
        exit 2
      fi
      echo "STATUS api_hiccup busy ${BUSY}/${MAX_BUSY} next=${POLL}s"
      sleep "$POLL"
      continue
    fi
    # 其余（尤其 7=连接被拒）当作服务真的没了：少数几次就退出，别让故障闷着。
    FAILS=$((FAILS + 1))
    if (( FAILS >= MAX_FAILS )); then
      echo "WATCHER_API_UNREACHABLE 连续 ${FAILS} 次探测失败（curl rc=${CURL_RC}），退出交由 /loop 兜底"
      exit 2
    fi
    echo "STATUS api_hiccup ${FAILS}/${MAX_FAILS} rc=${CURL_RC} next=${POLL}s"
    sleep "$POLL"
    continue
  fi
  FAILS=0
  BUSY=0
  if json_true actionable "$RESP"; then
    echo "ACTIONABLE ${RESP}"
    exit 0
  fi
  # 项目解析不出时服务端会说哪些信号聋了。全聋就退出把话交给 Leader：后台里打印没人看，
  # 守下去只会把"永远不会醒"伪装成"暂时没事"。
  WARNING="$(json_str warning "$RESP")"
  if json_true deaf "$RESP"; then
    echo "WATCHER_DEAF ${WARNING}${PROJECT_HINT}"
    exit 5
  fi
  if [ -n "$WARNING" ] && [ "$WARNING" != "$LAST_WARNING" ]; then
    echo "WARNING ${WARNING}${PROJECT_HINT}"
    LAST_WARNING="$WARNING"
  fi
  # 滚动 watermark（单调水位，同一事件不重复报），继续睡；带 warning 是降级守望，不算良性
  NEW_SINCE="$(json_str watermark "$RESP")"
  [ -n "$NEW_SINCE" ] && SINCE="$NEW_SINCE"
  if [ -n "$WARNING" ]; then
    echo "STATUS degraded next=${POLL}s"
  else
    echo "STATUS benign next=${POLL}s"
  fi
  sleep "$POLL"
done
