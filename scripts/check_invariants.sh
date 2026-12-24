#!/usr/bin/env bash
# 红线不变量检查 — 把靠记忆维护的红线做成可执行检查。
# 每条检查对应一个真实踩过的事故（docs/knowledge-layer-design.md P0）。
# 用法: bash scripts/check_invariants.sh   （仓库根目录执行；CI 与本地通用）
# 退出码: 0=全过（警告不拦）, 1=有违规

set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
FAIL=0
warn() { printf '⚠️  [%s] %s\n' "$1" "$2"; }
fail() { printf '❌ [%s] %s\n' "$1" "$2"; FAIL=1; }
ok()   { printf '✅ [%s] %s\n' "$1" "$2"; }

# ── I1: hook 副本三方对钉（事故: 715acc8 跨项目守卫只存在于从不分发的 src 副本）──
# 双向集合比较 + 显式白名单：旧版只从 plugin 侧遍历并 `[ -f "$twin" ]` 跳过缺失，
# 于是「孪生副本不存在」和「只在 src 侧新增的文件」两类漂移全部静默漏检。
# 第三方 = Codex 适配器的 hook 目录。共用核心（hook_core.py）在三处各存一份且必须
# 逐字节相同——这是「一核两适配器」里「核只有一份」的机检形态。适配器自有的入口脚本
# 反过来禁止出现在两个 CC 目录里：同名文件会让「这份运行时文件属于哪个 harness」无从
# 判读，也会让上面那组逐字节断言失去意义。第三目录缺失只 warn 不红——它在适配器尚未
# 落地的机器与 CI 上本就不存在，红了就是假红。
I1_OUT="$(python3 - <<'EOF'
import filecmp, importlib.util, os, sys

# 允许单侧存在的文件（各有明确理由，新增须在此显式登记）
PLUGIN_ONLY = {
    "auto_install.py",  # 插件自愈入口：从链外把链装起来，装进包内副本反而递归
}
SRC_ONLY = {
    "__init__.py",      # 包声明，不是 CC hook
}

def pys(d):
    return {f for f in os.listdir(d) if f.endswith(".py")}

plugin, src = "plugin/hooks", "src/aiteam/hooks"
codex_dir = "plugin/harness/codex/hooks"
surface_path = "plugin/harness/codex/surface.py"
p, s = pys(plugin), pys(src)
problems = []
for name in sorted((p - s) - PLUGIN_ONLY):
    problems.append(f"{name}: 只在 plugin/hooks 存在，缺 src/aiteam/hooks 孪生副本")
for name in sorted((s - p) - SRC_ONLY):
    problems.append(f"{name}: 只在 src/aiteam/hooks 存在（不会被分发，等于死代码）")
for name in sorted(p & s):
    if not filecmp.cmp(f"{plugin}/{name}", f"{src}/{name}", shallow=False):
        problems.append(f"{name}: 双副本内容漂移")
for name in sorted(PLUGIN_ONLY & s):
    problems.append(f"{name}: 白名单声明为 plugin 独有，却出现在 src/aiteam/hooks")

# 入口从注册表派生，配套模块单独显式登记；模块不是 handler，不改变授信面。
codex_only = set()
codex_entries = set()
codex_support = set()
if os.path.isfile(surface_path):
    spec = importlib.util.spec_from_file_location("_codex_surface_i1", surface_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    codex_entries = set(getattr(mod, "CODEX_HOOK_SCRIPTS", ()))
    support = getattr(mod, "CODEX_SUPPORT_MODULES", ())
    if (not isinstance(support, tuple)
            or any(not isinstance(name, str) or os.path.basename(name) != name
                   or "\\" in name or not name.endswith(".py") for name in support)):
        problems.append("CODEX_SUPPORT_MODULES 必须是同目录 Python 文件名的 tuple")
    else:
        codex_support = set(support)
        if len(codex_support) != len(support):
            problems.append("CODEX_SUPPORT_MODULES 存在重复登记")
        if codex_support & codex_entries:
            problems.append("配套模块与 Hook 入口重复登记")
    # 声明为共用副本的配套模块不算适配器私有：下面按三方逐字节一致核对，缺一份就红。
    codex_only = codex_entries | (codex_support - set(getattr(mod, "CODEX_SHARED_COMPANIONS", ())))
for name in sorted(codex_only & (p | s)):
    where = " / ".join(d for d, files in ((plugin, p), (src, s)) if name in files)
    problems.append(f"{name}: 适配器私有文件名污染了 CC hook 目录（{where}）")

if os.path.isdir(codex_dir):
    c = pys(codex_dir)
    for name in sorted(codex_support):
        path = os.path.join(codex_dir, name)
        if not os.path.isfile(path) or os.path.islink(path):
            problems.append(f"{name}: 已登记配套模块缺失或不是独立普通文件")
    shared = sorted(c & p & s)
    for name in shared:
        if not filecmp.cmp(f"{plugin}/{name}", f"{codex_dir}/{name}", shallow=False):
            problems.append(f"{name}: 共用核心第三副本与 plugin/hooks 漂移")
    for name in sorted((c - p) - codex_only):
        problems.append(f"{name}: 只在 {codex_dir} 存在且未登记为入口或配套模块")
    for name in sorted((c & p) - s):
        problems.append(f"{name}: 在 CC 侧只有 plugin 一份，三方对钉不成立")
    third = (f"；Codex 面 {len(shared)} 个共用核心三方一致，"
             f"{len(codex_entries)} 个入口与 {len(codex_support)} 个配套模块未污染 CC 目录")
else:
    third = "；Codex 面 hooks 目录缺失，三方对钉跳过"

if problems:
    print("\n".join(problems))
    sys.exit(1)
head = "" if os.path.isdir(codex_dir) else "SKIPPED_CODEX "
print(f"{head}{len(p & s)} 对 CC 孪生副本逐字节一致"
      f"（白名单豁免 {len(PLUGIN_ONLY | SRC_ONLY)} 个）{third}")
EOF
)" && I1_OK=1 || I1_OK=0
if [ "$I1_OK" -eq 1 ]; then
  case "$I1_OUT" in
    SKIPPED_CODEX*) warn I1 "hook 副本三方对钉（${I1_OUT#SKIPPED_CODEX }）" ;;
    *)              ok   I1 "hook 副本三方对钉（${I1_OUT}）" ;;
  esac
else
  fail I1 "hook 副本集合不匹配 —— plugin/hooks 与 src/aiteam/hooks 必须同名同内容，
Codex 适配器目录只许放共用核心的逐字节副本、已登记入口与配套模块:
$I1_OUT"
fi

# ── I1b: 遗留 send_event 副本禁令（M27: 根 hooks/ 与 .claude/hooks/ 死副本曾漂移达 79 行）──
# 入口冻结 + hook_core 共用：CC 入口 send_event.py 的真相源只有 plugin/hooks 一份，
# 字节由 I1c 冻结；两 harness 共享的加工逻辑走 hook_core.py，由 I1 三方逐字节对钉。
# 三条一起把「复制一份改改」这条老路堵死——旧副本禁令挡树内死副本，入口冻结挡对唯一
# 真本的悄悄改写，共用核心则让本该共享的东西有个不必复制的去处。
I1B_BAD=""
[ -f hooks/send_event.py ] && I1B_BAD="$I1B_BAD hooks/send_event.py"
[ -f .claude/hooks/send_event.py ] && I1B_BAD="$I1B_BAD .claude/hooks/send_event.py"
if [ -n "$I1B_BAD" ]; then
  fail I1b "遗留 send_event 副本死灰复燃:$I1B_BAD —— 真相源只有 plugin/hooks/send_event.py\
（src/aiteam/hooks 镜像由 I1 保证，字节由 I1c 冻结，共享逻辑走 hook_core.py）"
else
  ok I1b "无遗留 send_event 副本"
fi

# ── I1c: hook 入口哈希冻结（「CC 入口原样不动、哈希不变可机检」的落点）──
# 字母后缀的子编号不占 I 号：⑥ 类锚的真相源正则是 `^# ── I[0-9]+:`，I1b/I1c 这类
# 后缀写法天然不计入，README 的不变量条数只数主编号。新增子编号沿用此写法。
# 冻结档 scripts/hook_entry_freeze.json 是单一真相源，与 CC 差分回放测试共读同一份。
# 解冻只能走核心 PR，且须同批重算差分 golden 并在 PR 里人审 golden diff。
I1C_OUT="$(python3 - <<'EOF'
import hashlib, json, os, sys

FREEZE = "scripts/hook_entry_freeze.json"
if not os.path.isfile(FREEZE):
    print(f"{FREEZE} 缺失 —— 入口冻结档是「入口未被改写」的唯一凭据，不得删除")
    sys.exit(1)
frozen = json.load(open(FREEZE, encoding="utf-8"))
if not frozen:
    print(f"{FREEZE} 为空 —— 空冻结档等于没有冻结")
    sys.exit(1)
problems = []
for path, expect in sorted(frozen.items()):
    if not os.path.isfile(path):
        problems.append(f"{path}: 冻结档登记的入口文件不存在")
        continue
    actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
    if actual != expect:
        problems.append(f"{path}: sha256 {actual[:12]}… ≠ 冻结值 {expect[:12]}…")
if problems:
    print("\n".join(problems))
    sys.exit(1)
print(f"{len(frozen)} 个入口与冻结档逐位相符")
EOF
)" && I1C_OK=1 || I1C_OK=0
if [ "$I1C_OK" -eq 1 ]; then
  ok I1c "hook 入口哈希冻结（${I1C_OUT}）"
else
  fail I1c "hook 入口字节变了 —— 解冻只能走核心 PR，且须同批重算 CC 差分 golden 并人审 diff:
$I1C_OUT"
fi

# ── I1d: 入口桩账本覆盖在发的桩（docs/atomic-install-design.md §3.12）──
# 链根目录上每个注册入口都是 entry_stub.py 的字节；安装器凭 hook_versions.STUB_SHA256 认出
# 「这是 OS 的桩」才会刷新或删除它。在发的桩字节不在账本里，下一次更新就会把自己的桩当成
# 用户文件留下。账本只增不删。
I1D_OUT="$(python3 - <<'EOF'
import hashlib, importlib.util, sys
spec = importlib.util.spec_from_file_location("_i1d_hook_versions", "plugin/hooks/hook_versions.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
digest = hashlib.sha256(open("plugin/hooks/entry_stub.py", "rb").read()).hexdigest()
if digest not in module.STUB_SHA256:
    print(f"plugin/hooks/entry_stub.py 的 sha256 {digest[:12]}… 不在 hook_versions.STUB_SHA256 里（把它追加进去，旧值保留）")
    sys.exit(1)
print(f"在发的桩在账本里（账本 {len(module.STUB_SHA256)} 个版本）")
EOF
)" && I1D_OK=1 || I1D_OK=0
if [ "$I1D_OK" -eq 1 ]; then
  ok I1d "入口桩账本（${I1D_OUT}）"
else
  fail I1d "入口桩账本漏了在发的桩:
$I1D_OUT"
fi

# ── I2: 版本五处锁步（事故: 7be8cd8 之前 9 处发散 0.0.0–1.6.1）──
I2_OUT="$(python3 - <<'EOF'
import json, re, sys
vals = {}
vals['pyproject'] = re.search(r'^version = "([^"]+)"', open('pyproject.toml').read(), re.M).group(1)
vals['__init__'] = re.search(r'__version__ = "([^"]+)"', open('src/aiteam/__init__.py').read()).group(1)
vals['plugin.json'] = json.load(open('plugin/.claude-plugin/plugin.json'))['version']
for tag, p in (('marketplace(plugin)', 'plugin/.claude-plugin/marketplace.json'),
               ('marketplace(root)', '.claude-plugin/marketplace.json')):
    d = json.load(open(p))
    plugins = d.get('plugins') or []
    vals[tag] = plugins[0].get('version') if plugins else d.get('version')
uniq = set(vals.values())
if len(uniq) != 1:
    print('MISMATCH ' + ', '.join(f'{k}={v}' for k, v in vals.items()))
    sys.exit(1)
print('VERSION ' + uniq.pop())
EOF
)" || true
case "$I2_OUT" in
  VERSION*) ok I2 "版本五处一致 (${I2_OUT#VERSION })" ;;
  *)        fail I2 "版本号漂移: ${I2_OUT#MISMATCH }" ;;
esac

# ── I3: 双 dist bundle 一致（事故: 发版日 plugin/dashboard-dist 滞后半天，人工才发现；
#     0914 反例: 主 checkout 本地 dist 反而比跟踪面旧两天，照旧提示直接拷贝会把新包盖成旧包——
#     脚本判不出哪边新，修法只能是先从源码重建再同步）。
#     实现在 scripts/check_dashboard_dist.py：除 JS 文件名外，CSS 文件名、index.html 逐字节、
#     index.html 引用的 assets/ 资源（必须存在且两份相同）一并比对（2026-10-16 审查补：只换
#     CSS 或 index.html 指向不存在的 bundle 以前都是绿的）。只有一份 dist 时仍检查它自身的
#     引用完整性，CI 里也能抓到分发副本的白屏。──
if [ -f scripts/check_dashboard_dist.py ]; then
  I3_OUT="$(python3 scripts/check_dashboard_dist.py 2>&1)"
  case $? in
    0) ok I3 "双 dist 一致（${I3_OUT}）" ;;
    2) warn I3 "dist 目录缺失（未构建环境可忽略）: ${I3_OUT}" ;;
    *) fail I3 "dashboard/dist 与 plugin/dashboard-dist 不是同一次构建，或 index.html 引用了不存在的资源 —— 哪边新脚本判不出，别直接拷贝：先 (cd dashboard && npm run build)，再 rm -rf plugin/dashboard-dist && cp -R dashboard/dist plugin/dashboard-dist:
$I3_OUT" ;;
  esac
else
  fail I3 "scripts/check_dashboard_dist.py 缺失 —— 双 dist 一致性失去机检"
fi

# ── I4: dist 不落后于前端源码（警告级——src 改动未必影响产物，但落后超 1 天值得看）──
I4_OUT="$(python3 - <<'EOF'
import os, sys
def newest(root, exts):
    latest = 0.0
    for dp, _dn, fns in os.walk(root):
        if 'node_modules' in dp or '/dist' in dp:
            continue
        for fn in fns:
            if fn.endswith(exts):
                try: latest = max(latest, os.path.getmtime(os.path.join(dp, fn)))
                except OSError: pass
    return latest
src = newest('dashboard/src', ('.ts', '.tsx', '.css'))
try:
    dist = max(os.path.getmtime(os.path.join('dashboard/dist/assets', f))
               for f in os.listdir('dashboard/dist/assets'))
except Exception:
    sys.exit(0)
lag_h = (src - dist) / 3600
print(f'{lag_h:.1f}')
EOF
)" || I4_OUT="0"
if python3 -c "import sys; sys.exit(0 if float('${I4_OUT:-0}') > 24 else 1)" 2>/dev/null; then
  warn I4 "dashboard/dist 落后前端源码 ${I4_OUT} 小时 —— 若改动涉及 UI 请重新构建"
else
  ok I4 "dist 时效正常"
fi

# ── I5: venv 禁令（血泪史: ae57984..e2d0fbb，四类进程共享依赖，venv 隔离已被否决）──
I5_HITS="$(grep -rnE '(-m venv|virtualenv|venv\.create|activate_this|\.venv/bin)' src/aiteam --include='*.py' 2>/dev/null | grep -v '^\s*#' | grep -vE '#.*(venv|virtualenv)' || true)"
if [ -n "$I5_HITS" ]; then
  fail I5 "src/ 内出现 venv 创建/激活代码（红线）:
$I5_HITS"
else
  ok I5 "无 venv 违规"
fi

I5D_OUT="$(python3 scripts/check_desktop_sources.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I5d "$I5D_OUT"
else
  fail I5d "桌面程序的运行边界发生漂移
$I5D_OUT"
fi

# ── I6: README 数字机检（事故: 2026-07 审计发现 18 页/631+ 测试/30+ 生态工具三处数字腐烂，全部源于手工维护）──
I6_OUT="$(bash scripts/check_readme_numbers.sh 2>&1)"
if [ $? -eq 0 ]; then
  ok I6 "README 与指南数字和实测一致（版本/MCP 工具/页面/REST 端点/规则/测试/Agent 模板，双语）"
else
  fail I6 "README / 指南数字漂移 —— 双语文档与代码实测不符:
$I6_OUT"
fi

I6D_OUT="$(python3 scripts/check_desktop_baseline.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I6d "原有 CLI 命令、桌面入口和 MCP 安装入口齐全"
else
  fail I6d "桌面命令注册或入口发生漂移
$I6D_OUT"
fi

# ── I7: ruff lint 门禁（事故: 2026-07-21/22 两次 agent 交付代码未过 ruff 致公仓 CI Lint 红，人工验收清单靠不住，机器把关）──
if command -v ruff >/dev/null 2>&1; then
  I7_OUT="$(ruff check --quiet . 2>&1 || true)"
  if [ -z "$I7_OUT" ]; then
    ok I7 "ruff lint 全绿"
  else
    fail I7 "ruff lint 未过（公仓 CI 会红）:
$(echo "$I7_OUT" | head -20)"
  fi
else
  ok I7 "ruff 未安装，跳过（CI 仍会把关）"
fi

# ── I8: hook 注册面统一（事故: 2026-07-27 审计——源码安装与插件安装给出两个不同的 OS，
#        源码路径整整少 4 个事件，PreToolUse matcher 也对不上；README hook 数手工维护）──
I8_OUT="$(python3 scripts/check_hook_surface.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I8 "hook 注册面统一（install.py ↔ hooks.json ↔ 双语 README ↔ plugin.json）"
else
  fail I8 "hook 注册面漂移 —— 两条安装路径会装出不同的 OS:
$I8_OUT"
fi

# ── I9: MCP 工具参数描述（事故: 2026-07-28 审计——10 个参数在线上 schema 里没有描述，
#        全部源于 docstring 里 `limit / offset: Pagination.` 这类一行写多参，源码看着
#        写全了、解析器却拆不开。tool search 时代没描述的参数等于搜不到也猜不对）──
I9_OUT="$(python3 scripts/check_tool_param_descriptions.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I9 "MCP 工具面描述完整（${I9_OUT#✅ MCP 工具面描述完整: }）"
else
  fail I9 "MCP 工具/参数缺 description —— 缺描述的参数在 tool search 里搜不到:
$I9_OUT"
fi

# ── I10: 表集合一致（事故: 2026-07-28 D0 取证——Mac 库 07-06 全新建库，Win 侧内容从未随迁，
#        而没有任何机检对照"代码认识的表"与"磁盘上的表"，静默丢表要等到有人去读才发现）──
I10_OUT="$(python3 scripts/check_schema_tables.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I10 "表集合一致（${I10_OUT##*✅ 表集合一致: }）"
  echo "$I10_OUT" | grep '^⚠️' || true
else
  fail I10 "ORM 声明的表在库中缺失 —— 建表失败或换机丢表:
$I10_OUT"
fi

# ── I11: 时钟约定统一（事故: 2026-07-28——核心域写本地墙钟、ecosystem 域写 UTC，
#        SQLite 落库把 offset 静默剥掉，两制的行长得一模一样，跨域比较偏 8 小时且
#        不抛异常。它活了几个月，一次审计抓到三处。双墙钟不是谁决定的，是一个模块
#        一个模块随手写出来的——没有机检，同样的事会再发生且同样没人看见）──
I11_OUT="$(python3 scripts/check_clock_convention.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I11 "时钟约定统一（${I11_OUT#✅ 时钟约定统一: }）"
else
  fail I11 "库里出现了第二个时钟 —— 这类错不抛异常，只会悄悄偏一个时区:
$I11_OUT"
fi

# ── I12: 用量呈现面量纲白名单（立项时那句"1.862 亿 token 已在库里"口径就是错的——
#        workflow_agents.tokens 是末轮上下文水位，与用量累加实测差 5~25 倍。混口径的
#        下一步就是混量纲：把 token 折成金额、折成工时、折成"相当于多少人天"。P1 定死
#        只以 token 表达，且用白名单而非禁用词表——黑名单漏一个写法就破防）。
#        多 harness 后本条多管一层：四层可加性要覆盖每个 harness × 每一层，其中"线上
#        有这个字段但没验证过它是真的"这一档必须显式标出来（wire_present_unverified），
#        不能与"确实可得"混成一格——空格与未标注的格子都算漂移 ──
I12_OUT="$(python3 scripts/check_usage_dimensions.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I12 "用量量纲白名单（${I12_OUT#✅ 量纲白名单通过: }）"
else
  fail I12 "用量呈现面出现白名单外的量纲 —— 只许 token 四层/次数/时长毫秒/百分比:
$I12_OUT"
fi

# ── I13: 覆盖率同屏红线（纪律① no-data≠zero 的呈现面形态：一个 token 数值脱离口径
#        与分母就没有意义。子 agent 用量的实测覆盖率是 11/2450 = 0.4%，此时报出一个
#        孤立总量就是局部冒充全貌。页面标注是软约束，所以这条钉在类型层——口径必须
#        写在字段旁边，聚合面必须与分母同层返回）。
#        多 harness 后覆盖率按 harness 与桶分列，并增一条活性断言：归因链断掉时表面
#        看不出异常，分子会安静地停在 0 而分母照常增长。活性判据必须两列同校验——单
#        列启发式实测误命中 291 行；结构性不可达的那一类进免检桶、不进分母；生产滚动
#        桶与夹具冻结桶同屏分列且禁止相加，生产桶呈现必带统计时点 ──
I13_OUT="$(python3 scripts/check_usage_coverage.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I13 "覆盖率同屏红线（${I13_OUT##*✅ 覆盖率同屏红线通过: }）"
  echo "$I13_OUT" | grep '^⚠️' || true
else
  fail I13 "token 数值脱离口径/分母出现 —— 未归因不呈现就是局部冒充全貌:
$I13_OUT"
fi

# ── I14: 历史回采三条硬约束（设计 §6.4）。回采脚本一次改写两千余行生产数据，其中第一条
#        错了就无法挽回：workflow_agents.tokens 是 ctx_last 口径，回采产出的是 usage_sum，
#        实测差 5~25 倍——写进去等于把混口径永久固化进历史且事后不可分辨（R3）。所以这条
#        检查是行为式的：真建临时库、真跑一次 --apply、真比对禁改列的逐行 sha256 指纹，
#        文本扫描挡不住动态拼出来的 SQL，"跑完那一列有没有变"挡得住。
#        回采器是两 harness 共用的，所以临时库里两种形状的行都要有：谓词一旦漏掉分级，
#        另一个 harness 的行会被当成同形状回采，写进去同样不可分辨、同样不可挽回 ──
I14_OUT="$(python3 scripts/check_backfill_safety.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I14 "回采红线（${I14_OUT#✅ 回采红线通过: }）"
else
  fail I14 "历史回采硬约束失守 —— ctx_last 列被污染 / 覆盖率分窗合并 / 幂等或 dry-run 失效:
$I14_OUT"
fi

# ── I15: Codex hook 清单生成期 schema（清单写错了不会报错，只会安静地少一个 handler：
#        宿主对不认识的事件名一声不吭地跳过，对写错面的 matcher 也是——两者的表现形态
#        都是"什么都没发生"，与"这次确实没触发"长得一模一样。所以清单与注册表必须 1:1，
#        matcher 只许写 hook payload 面、禁止出现模型面带点全名，工具名映射键必须在主表
#        登记过，占位符成对、版本字面量只许住在两个常量里 ──
if [ -f scripts/check_codex_hook_surface.py ]; then
  I15_OUT="$(python3 scripts/check_codex_hook_surface.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I15 "Codex hook 清单 schema（${I15_OUT#\[OK\] I15/R8: }）"
  else
    fail I15 "Codex hook 清单与注册表不符 —— 写错的 handler 不会报错，只会永远不触发:
$I15_OUT"
  fi
else
  fail I15 "scripts/check_codex_hook_surface.py 缺失 —— I15 是清单唯一的生成期把关，删了等于没有"
fi

# ── I16: execpolicy rules 过宿主校验（rules 文件与宿主二进制都还没落地，本期只把机检
#        位子占住并如实报 warn。占位而不静默的理由：一条"暂时没有输入"的检查看得见，
#        一条根本不存在的检查看不见 ──
if [ -f scripts/check_codex_execpolicy.py ]; then
  I16_OUT="$(python3 scripts/check_codex_execpolicy.py 2>&1)"
  I16_RC=$?
  if [ "$I16_RC" -ne 0 ]; then
    fail I16 "宿主拒收 execpolicy rules:
$I16_OUT"
  else
    case "$I16_OUT" in
      \[WARN\]*) warn I16 "Codex execpolicy（${I16_OUT#\[WARN\] I16: }）" ;;
      *)         ok   I16 "Codex execpolicy（${I16_OUT#\[OK\] I16: }）" ;;
    esac
  fi
else
  fail I16 "scripts/check_codex_execpolicy.py 缺失 —— 位子被删掉就再没人记得这条该做"
fi

# ── I17: hook 授信锁与清单一致（宿主把授信记录钉在「清单路径 + 事件 + 组序号 + handler
#        序号」上，所以在中间插一条就会让它后面每一条静默失信——用户那边不会有任何提示，
#        只是从此不再触发。lock 只锁声明五元组、不锁脚本内容：换脚本不该要求重新授信，
#        锁了内容反而每次普通改码都喊狼来了 ──
if [ -f scripts/check_codex_trust_lock.py ]; then
  I17_OUT="$(python3 scripts/check_codex_trust_lock.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I17 "Codex hook 授信锁（${I17_OUT#\[OK\] I17: }）"
  else
    fail I17 "授信锁与清单不符 —— 发布前须预测失信清单，并在 Release notes 写明需重新授信:
$I17_OUT"
  fi
else
  fail I17 "scripts/check_codex_trust_lock.py 缺失 —— 没有它就无法预测哪几条会失信"
fi

# ── I17b: 授信槽位不得改嫁（I17 只比「锁 ↔ 本次清单」，看不见用户装的是哪一版，于是它
#        对跨版本的槽位复用是瞎的。宿主按位置记授信：中间摘掉或插入一条，同事件后面每条
#        都滑位并原样继承前任的授信——用户不会被重新询问，日志里也不会有一行。两种后果都
#        无声：没批准过的命令顶着旧授信跑，或批准过的从此不触发。基线是「上次发布面」，
#        发布时用 --advance 推进，推进那一刻正是写 Release notes 授信指引的时刻 ──
if [ -f scripts/check_codex_trust_drift.py ]; then
  I17B_OUT="$(python3 scripts/check_codex_trust_drift.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I17b "Codex 授信槽位（${I17B_OUT%%$'\n'*}）"
    echo "$I17B_OUT" | tail -n +2
  else
    fail I17b "授信槽位被复用 —— 旧授信会套到新命令上:
$I17B_OUT"
  fi
else
  fail I17b "scripts/check_codex_trust_drift.py 缺失 —— 跨版本的授信改嫁将重新变得不可见"
fi

# ── I18: AGENTS.md ≡ 标准头 + CLAUDE.md 共享段（CLAUDE.md 是正本，<!-- codex:end --> 之前
#        为两宿主共守的共享段、之后为 Claude Code 专属段；AGENTS.md 只取共享段。两份文件
#        必然发散——发散的那半边不会报错，只会让其中一个 harness 按过期规则干活。恒等式 +
#        体积闸 + 共享段无宿主专属词，压成一条机检；改 CLAUDE.md 的任何一批都必须同批重跑生成器 ──
if [ -f scripts/check_agents_md.py ]; then
  I18_OUT="$(python3 scripts/check_agents_md.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I18 "AGENTS.md 恒等（${I18_OUT#✅ I18: }）"
  else
    fail I18 "AGENTS.md 与 CLAUDE.md 共享段不等 / 超限 / 共享段含宿主专属词 —— 改了 CLAUDE.md 请同批跑 scripts/gen_agents_md.py:
$I18_OUT"
  fi
else
  fail I18 "scripts/check_agents_md.py 缺失 —— 两份规则文件失去唯一的对钉手段"
fi

# ── I19: Codex 夹具与 golden 绑定（夹具是采集器唯一的回归标尺，而标尺自己会烂：采集器
#        改了 golden 不重算、golden 改了没人复算、README 里的文件数与磁盘对不上，三种
#        腐烂都不会让任何测试变红。本条是薄壳——判据全在 pytest 那份实现里，这里只负责
#        让它进机检链路，并在 pytest 不可用时红而不是跳过 ──
if [ -f scripts/check_codex_fixtures.py ]; then
  I19_OUT="$(python3 scripts/check_codex_fixtures.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I19 "Codex 夹具接 golden（${I19_OUT#✅ I19 通过: }）"
  else
    fail I19 "夹具与 golden 失联 —— 采集器改了没重算，或 golden 改了没复算:
$I19_OUT"
  fi
else
  fail I19 "scripts/check_codex_fixtures.py 缺失 —— 夹具会重新掉出机检链路"
fi

# ── I20: 适配器安装隔离（「一核两适配器」是个关于「够不着」的断言，而够得着与够不着在
#        代码评审里长得差不多。三条静态断言把它变成机检：适配器不认识 CC 装在哪、CC 安装
#        器的取源集合没有长出第六项、两侧入口脚本零重名。运行时那一半（装两次结果逐字节
#        相同、CC 配置零改动）随安装器落地，本期只做静态半边 ──
if [ -f scripts/check_codex_isolation.py ]; then
  I20_OUT="$(python3 scripts/check_codex_isolation.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I20 "适配器安装隔离（${I20_OUT#\[OK\] I20: }）"
  else
    fail I20 "适配器越界 —— 装 CC 会捎上 Codex 文件，或适配器伸手进了 CC 安装路径:
$I20_OUT"
  fi
else
  fail I20 "scripts/check_codex_isolation.py 缺失 —— 单向边界失去唯一的机检背书"
fi

# ── I21: 旧信道共享名仍用于读存量消息，两侧的 reader 必须互斥且与 types.SHARED_NAMES 一致。
#        重名会让一侧读完清掉另一侧的徽章，漏登记又会把保留名误作普通收件名。 ──
if [ -f scripts/check_reader_identity.py ]; then
  I21_OUT="$(python3 scripts/check_reader_identity.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I21 "信道读者身份（${I21_OUT#\[OK\] I21: }）"
  else
    fail I21 "共享名冲突或与共享名表不一致 —— 一侧清零会连带吃掉另一侧的未读，或共享名被当成普通名字:
$I21_OUT"
  fi
else
  fail I21 "scripts/check_reader_identity.py 缺失 —— 两侧共用 reader 将无人拦截"
fi

# ── I22: 用户提示单出口（hook 直接写 systemMessage 或面向用户的措辞，会绕过前缀、160 列、
#        着色门槛、宿主字段白名单与每会话预算——提示噪声正是这样一条条长出来的；
#        另查源码安装把 hook 依赖的 user_notice.py 一并复制，漏了它，所有用户行静默消失）──
if [ -f scripts/check_user_notice_exit.py ]; then
  I22_OUT="$(python3 scripts/check_user_notice_exit.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I22 "用户提示单出口（${I22_OUT#\[OK\] I22: }）"
  else
    fail I22 "有 hook 绕过 user_notice 直接对用户说话，或安装面漏了它依赖的模块:
$I22_OUT"
  fi
else
  fail I22 "scripts/check_user_notice_exit.py 缺失 —— 用户提示单出口失去机检"
fi

# ── I23: 项目级 agent 恰为槽位填充的合成结果（.claude/agents 在本仓库里整份顶替同名的
#        plugin/agents；分发版改了而项目级没跟上，本仓库派出去的永远是旧模板——这个目录
#        曾因 22 份过期副本被整个删掉过一次）。判据于任务 0daeae48 由「前缀扩展」换成「逐字节
#        等于 .claude/agent-slots 的合成结果、不许手写项目级 agent」（维护者 2026-11-28 裁定）──
if [ -f scripts/check_project_agents.py ]; then
  I23_OUT="$(python3 scripts/check_project_agents.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I23 "项目级 agent（${I23_OUT#\[OK\] I23: }）"
  else
    fail I23 "项目级 agent 缺失、手写或与合成结果漂移 —— 本仓库里派工会拿到过期模板:
$I23_OUT"
  fi
else
  fail I23 "scripts/check_project_agents.py 缺失 —— 项目级模板漂移将无人拦截"
fi

# ── I24: 注入清洗只许两份（事故: 信道那份清洗修成整类替换 Unicode C 类字符后，会话启动与
#        子 agent 注入各自那份仍只折叠空白，RLO/零宽字符/控制字节照样进模型上下文；各写各的
#        清洗函数就是这个洞的来路）。两份是分层边界（0925 Leader 裁定）：hook 侧
#        hook_core._sanitize_inline（三份逐字节副本，hook 只能用标准库）与服务端
#        aiteam/text_safety.clean_text（services/notices/render 重新导出），二者输出由
#        tests/unit/test_sanitize_parity.py 对钉。
#        两道检查：
#        ① 按名字：这两个名字的定义（def 或 lambda 赋值）只许在各自的家里。边界：它只认名字，
#           换个名字另写一份抓不到，那一类靠 ②。已知例外：user_notice.py 三份副本里的
#           clean_text 是服务端 text_safety.clean_text 的 hook 侧镜像（本地提示渲染用，早于本条存在），
#           同样由对钉测试管住，是否并入 hook_core 待定。
#        ② 按语义：非测试代码里 unicodedata.category 只许出现在下列白名单文件（含 import 别名
#           与 from unicodedata import category）。新写一份按类别过滤的清洗器，无论叫什么都红。
#           白名单里 user_notice.py 是用户行门槛（另一用途），channel_unread_codex.py 的 _quoted
#           是已知例外，待并入 hook_core。tests/ 不扫：测试用它做判据与对照实现。
#           边界：② 只认 category 的直接引用；str.isprintable 之类不经 unicodedata 的写法、
#           getattr 取 category 的写法都不在视野内，靠审查。
#        ①的名单另含 text_safety.strip_invisible（外部抓取的长文入库清洗，只删 scan_invisible
#        拒收的码点、保留排版）：它不经 unicodedata.category，②看不见另写的一份，故按名字守住
#        只此一份。
#        ③ 按字符表：strip 与 scan 都靠字符表而非 category，换名另写一份（借 _INVISIBLE 做
#           sub 而不认旗帜，或自拼一个只含零宽/双向控制符的正则）①②都看不见。所以非测试代码里
#           text_safety.py 之外不得引用 _INVISIBLE、_RGI_TAG_FLAGS、INVISIBLE_RANGES（名字、属性、
#           from-import，以及值恰为这三个名字的字符串字面量，即 getattr/hasattr/vars()[...] 的写法），
#           ②的白名单之外也不得有含格式类不可见码点的字符串或 bytes 字面量（INVISIBLE_RANGES 里
#           U+00AD 起的各段，即零宽、双向控制、BOM、tag 块等）。判的是字面量真含的码点，加上字面量
#           文本里写出的反斜杠 u、反斜杠 U、反斜杠 x、反斜杠 N 转义（原始字符串里的正则转义由 re 模块
#           解码，照样生效）；bytes 按 UTF-8 解码后同样判。
#           C0/C1 控制符不在其内：处理终端颜色码的代码合法地写 ESC。
#           边界：chr(0x200B) 这类运行时拼出的码点、拼接或格式化出来的名字与转义、eval/exec 的字符串、
#           从文件或配置读入的字符表都看不见，靠审查。
#        扫描含未跟踪文件，语法解析 ──
I24_OUT="$(python3 - <<'EOF'
import ast, re, subprocess, sys, unicodedata

TABLE_HOME = "src/aiteam/text_safety.py"
TABLE_NAMES = {"_INVISIBLE", "_RGI_TAG_FLAGS", "INVISIBLE_RANGES"}
_table = next((node.value for node in ast.parse(open(TABLE_HOME, encoding="utf-8").read()).body
               if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "INVISIBLE_RANGES"),
              None)
if _table is None:
    print(f"{TABLE_HOME}: 找不到 INVISIBLE_RANGES 的注解赋值（③ 的码点表从这里读）")
    sys.exit(1)
FORMAT_RANGES = [(low, high) for low, high in ast.literal_eval(_table) if low > 0x9F]
# Escapes written out in the text of a literal (a raw-string regex keeps them; re decodes them).
ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2})|N\{([^}]*)\})")


def _code_points(value):
    text = value if isinstance(value, str) else value.decode("utf-8", "ignore")
    points = [ord(ch) for ch in text]
    for match in ESCAPE.finditer(text):
        hex_digits = match.group(1) or match.group(2) or match.group(3)
        if hex_digits:
            points.append(int(hex_digits, 16))
        else:
            try:
                points.append(ord(unicodedata.lookup(match.group(4))))
            except KeyError:
                pass
    return points

HOMES = {
    "_sanitize_inline": {"plugin/hooks/hook_core.py", "src/aiteam/hooks/hook_core.py",
                         "plugin/harness/codex/hooks/hook_core.py"},
    "clean_text": {"src/aiteam/text_safety.py", "plugin/hooks/user_notice.py",
                   "src/aiteam/hooks/user_notice.py", "plugin/harness/codex/hooks/user_notice.py"},
    "strip_invisible": {"src/aiteam/text_safety.py"},
}
CATEGORY_ALLOWED = HOMES["_sanitize_inline"] | HOMES["clean_text"] | {
    "plugin/harness/codex/hooks/channel_unread_codex.py",
}
files = subprocess.run(
    ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*.py"],
    capture_output=True, text=True, check=True,
).stdout.splitlines()
defined, problems, category_files = set(), [], set()
for path in files:
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    except (OSError, SyntaxError, UnicodeError):
        continue
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases |= {a.asname or a.name for a in node.names if a.name == "unicodedata"}
    for node in ast.walk(tree):
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
            name = next((t.id for t in node.targets if isinstance(t, ast.Name)), None)
        if name in HOMES:
            if path in HOMES[name]:
                defined.add((name, path))
            else:
                problems.append(f"{path}:{node.lineno}: 另写了一份 {name}，应改为引用已有的那一份")
        if path.startswith("tests/"):
            continue
        if isinstance(node, ast.Name):
            referenced = node.id
        elif isinstance(node, ast.Attribute):
            referenced = node.attr
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            referenced = node.value  # getattr(ts, "..."), vars(ts)["..."]
        elif isinstance(node, ast.ImportFrom):
            referenced = next((a.name for a in node.names if a.name in TABLE_NAMES), None)
        else:
            referenced = None
        if referenced in TABLE_NAMES and path != TABLE_HOME:
            problems.append(f"{path}:{node.lineno}: 引用了 text_safety 的字符表 {referenced}，"
                            "像是又一份清洗或扫描；应调用 clean_text / scan_invisible / strip_invisible")
        if (isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
                and path not in CATEGORY_ALLOWED
                and any(low <= cp <= high for cp in _code_points(node.value) for low, high in FORMAT_RANGES)):
            problems.append(f"{path}:{node.lineno}: 字面量含格式类不可见码点（字面字符或写出的转义），"
                            "像是另拼了一张清洗字符表；应调用 text_safety 的函数")
        uses = (
            (isinstance(node, ast.Attribute) and node.attr == "category"
             and isinstance(node.value, ast.Name) and node.value.id in aliases)
            or (isinstance(node, ast.ImportFrom) and node.module == "unicodedata"
                and any(a.name == "category" for a in node.names))
        )
        if uses:
            category_files.add(path)
            if path not in CATEGORY_ALLOWED:
                problems.append(f"{path}:{node.lineno}: 用了 unicodedata.category，"
                                "像是又一份按类别过滤的清洗器；应引用 hook_core 或 clean_text")
for name, homes in HOMES.items():
    for path in sorted(homes - {p for n, p in defined if n == name}):
        problems.append(f"{path}: 缺少 {name} 定义")
if problems:
    print("\n".join(problems))
    sys.exit(1)
print(f"_sanitize_inline 3 份 + clean_text 1+3 份（服务端 + user_notice 镜像）+ strip_invisible 1 份，别处 0 份；unicodedata.category 仅见于白名单 {len(category_files)} 个文件；字符表零外引、白名单外零格式码点字面量")
EOF
)"
if [ $? -eq 0 ]; then
  ok I24 "注入清洗只许两份（${I24_OUT}）"
else
  fail I24 "注入清洗出现第三份实现，或白名单外按类别过滤:
$I24_OUT"
fi

# ── I25: hook 投递单出口 + 无后台（事故: send_event 把 HTTPError 与拒连都写成 "API unreachable"，
#        读超时落进通用 error，400/5xx/拒连/超时混在同一条 stderr 里，丢事件率无从拆分；
#        permission_denied_recovery 另有一条自写 POST，失败连 stderr 都没有）。hook 侧往
#        /api/hooks/event 发请求的代码只许在下列文件里：CC 的 hook_delivery.py（分类 + 本机账，
#        两份副本）、send_event.py 缺 hook_delivery 时的回退分支（两份）、hook_core 的
#        post_event（Codex 入口用，三份）、Codex 的 completion 补投。其余 hook 一律调
#        hook_delivery.post_body，不留豁免。
#        /api/hooks/cc 是 Claude Code 自己投递的入口：它只许写在登记表 http_hooks.py 里，和更新前就开着的
#        会话仍在运行的守卫旧入口 workflow_reminder.py 里（它问的是 /api/hooks/cc/guard，要拿回答，不是投递
#        事件；随旧入口一起删）。各两份副本。
#        两道检查：
#        ① 扫 plugin/hooks、src/aiteam/hooks、plugin/harness/*/hooks 下全部 .py（含未跟踪），
#           语法解析后找含这两个路径的字符串常量（f-string 的字面段也算），docstring 不算。
#           边界：路径拆成几段再拼（+ 拼接、% 格式化、join）、写成 bytes 字面量、从配置读出来的
#           写法都看不见，靠审查。
#        ② hook_delivery.py 不得引入后台执行手段：import（含 from … import）threading/_thread/
#           sched/subprocess/multiprocessing/asyncio/concurrent/signal/ctypes/importlib；
#           os 上的 fork/forkpty/system/popen/exec*/spawn*/posix_spawn*，无论写成 os.xxx 还是
#           from os import xxx；以及直接调用 __import__。hook 是跑完即退的短进程，补投只能由
#           后续 hook 调用顺带完成（「无定时器/后台守护」）。
#           边界：只认上述名字的直接写法。getattr(os, "fork")、eval/exec 字符串、借道其他模块
#           （例如某个已导入模块再去 import threading）都看不见。这类靠 I1c 对 hook_delivery 的
#           sha 冻结（任何改动都要重算 golden 并人审）与审查兜底；② 只是防手滑的第二道线。
#        ③ 补投队列的热路径预算与容量是写死的上限（补投只在别的 hook 成功之后顺带做，
#           它每多花一毫秒都记在宿主的工具调用上）：hook_delivery 的模块级常量须为数字字面量，
#           且 DRAIN_BUDGET_S ≤ 0.5、DRAIN_MAX_POSTS ≤ 10、DRAIN_IF_POSTED_WITHIN_S ≤ 0.5、
#           MAX_PENDING ≤ 1000、MAX_ATTEMPTS ≤ 10、RECORD_TTL_S ≤ 7 天（服务端补投标记的
#           回溯窗口，更老的 origin_at 会被改成当前时间）、MAX_RECORD_BYTES ≤ 256KB（每条
#           补投记录的落盘上限：tool_input 不受 send_event 截断，不设上限时一次大文件 Write
#           失败就落盘同样大小，500 条可达数百 MB）。缺一个常量同样报红。
#           边界：③ 只看模块级的字面量赋值。调用处传入的参数（如 drain(budget_s=…)）、循环里
#           的上界表达式、exec 执行的字符串都看不见，这些由 I1c 对 hook_delivery 的 sha 冻结
#           （改动须重算并人审）兜底。──
I25_OUT="$(python3 - <<'EOF'
import ast, subprocess, sys

TARGET = "/api/hooks/event"
ALLOWED = {
    TARGET: {
        "plugin/hooks/hook_delivery.py", "src/aiteam/hooks/hook_delivery.py",
        "plugin/hooks/send_event.py", "src/aiteam/hooks/send_event.py",
        "plugin/hooks/hook_core.py", "src/aiteam/hooks/hook_core.py",
        "plugin/harness/codex/hooks/hook_core.py",
        "plugin/harness/codex/hooks/codex_completion_delivery.py",
    },
    "/api/hooks/cc": {
        "plugin/hooks/http_hooks.py", "src/aiteam/hooks/http_hooks.py",
        "plugin/hooks/workflow_reminder.py", "src/aiteam/hooks/workflow_reminder.py",
    },
}
DELIVERY = ("plugin/hooks/hook_delivery.py", "src/aiteam/hooks/hook_delivery.py")
BANNED_MODULES = {"threading", "_thread", "sched", "subprocess", "multiprocessing",
                  "asyncio", "concurrent", "signal", "ctypes", "importlib"}
BANNED_OS = {"fork", "forkpty", "system", "popen"}
BANNED_OS_PREFIXES = ("exec", "spawn", "posix_spawn")


def banned_os(name):
    return name in BANNED_OS or name.startswith(BANNED_OS_PREFIXES)
files = subprocess.run(
    ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--",
     "plugin/hooks/*.py", "src/aiteam/hooks/*.py", "plugin/harness/*/hooks/*.py"],
    capture_output=True, text=True, check=True,
).stdout.splitlines()
problems, posters = [], set()
for path in sorted(set(files)):
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    except FileNotFoundError:
        continue
    except (OSError, SyntaxError, UnicodeError) as exc:
        problems.append(f"{path}: 无法解析（{type(exc).__name__}），I25 看不见它")
        continue
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docstrings:
            continue
        for target, allowed in ALLOWED.items():
            if target not in node.value:
                continue
            if target == TARGET:
                posters.add(path)
            if path not in allowed:
                problems.append(f"{path}:{node.lineno}: 自行 POST {target}，应改走 hook_delivery.post_body")
    if path in DELIVERY:
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in BANNED_MODULES:
                    problems.append(f"{path}:{node.lineno}: import {name}，hook 投递不得有后台执行")
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if banned_os(alias.name):
                        problems.append(f"{path}:{node.lineno}: from os import {alias.name}，"
                                        "hook 投递不得有后台执行")
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "os" and banned_os(node.attr)):
                problems.append(f"{path}:{node.lineno}: os.{node.attr}，hook 投递不得有后台执行")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "__import__"):
                problems.append(f"{path}:{node.lineno}: __import__()，hook 投递不得有后台执行")
for path in DELIVERY:
    if path not in files:
        problems.append(f"{path}: 缺失 —— hook 投递单出口不存在")
        continue
    BOUNDS = {"DRAIN_BUDGET_S": 0.5, "DRAIN_MAX_POSTS": 10, "DRAIN_IF_POSTED_WITHIN_S": 0.5,
              "MAX_PENDING": 1000, "MAX_ATTEMPTS": 10, "RECORD_TTL_S": 7 * 24 * 60 * 60,
              "MAX_RECORD_BYTES": 256 * 1024}
    values = {}
    for node in ast.parse(open(path, encoding="utf-8").read()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                values[node.targets[0].id] = None
    for name, limit in BOUNDS.items():
        value = values.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value <= limit:
            problems.append(f"{path}: {name}={value!r}，须为 (0, {limit}] 内的数字字面量（补投热路径上限）")
if problems:
    print("\n".join(problems))
    sys.exit(1)
print(f"{len(posters)} 个文件含投递路径，全在白名单内；hook_delivery 两份无后台执行，补投预算与容量在上限内")
EOF
)"
if [ $? -eq 0 ]; then
  ok I25 "hook 投递单出口 + 无后台（${I25_OUT}）"
else
  fail I25 "hook 侧出现第二条投递路径，或 hook_delivery 引入了后台执行:
$I25_OUT"
fi

# ── I26: 点名唤醒构造闸（事故: 生产 API 进程的环境里带着拉起它的那个 CC 会话的收件 socket、
#        收件 token 与会话 id——MCP 自动拉起、os_restart_api、Codex 两个脚本拉起 API 都不传或
#        照抄 os.environ。持有这枚 token 的进程能以该会话子进程的身份往它的收件 socket 投帧，
#        宿主不会把它当外来 peer 降权；当时 fleet 拉起的 claude 还会带上拉起者的项目目录与会话标记，
#        该拉起路径已随 fleet_dispatch 退役）。
#        规格见 docs/wake-layer-relocation-design.md §8（I26 各条目）与 §2.3（批 0：API 不继承哪些会话变量）；
#        本机来源的修订见 docs/wake-native-local-design.md §5。
#        实现在 scripts/check_wake_push.py（语法解析，含未跟踪文件）：
#        ② (a) 每一处拉起 API 的调用带 env=，其值直接来自 session_env.scrub_session_env；提到
#              API 模块的字符串必须能追到一处受检的拉起，或登记为不拉起 / 进程内拉起（进程内
#              拉起须先调 scrub_process_env）；登记按「文件、作用域、字面量」逐条，一条只覆盖一处；
#           (b) API 模块首条语句自清（覆盖 aiteam up 与手工起服务），API 包以外不得 import 它；
#           (c) 必剔名单含收件变量前缀与 Claude Code/Codex 会话 id 变量名，剔除函数只有一份，剔除模块只导入标准库；
#           (d) 剔除模块与本机检以外不得出现收件 token 变量名；
#           (e) 推送代码（api/wake_push/ 下各文件与台账仓储）与 session_registry.py 不得出现 .key 结尾或 "auth" 字面量。
#        ① 推送入口 wake_on_message 在非测试代码里只在 PUSH_ENTRY_CALLERS 登记的函数里各调用 1 次（现在只有
#           send_channel_message；局域网路由接入时在那里登记第二个具名函数，变成恰好两处）；传输调用 .deliver
#           只在入口文件里出现 1 次；推送包外不得引用 TRANSPORT/TRANSPORTS、不得调 .deliver/.unreachable，
#           例外登记在 TRANSPORT_USERS 并写理由（现在只有 B0 验收脚本）；src/ 与 plugin/ 下
#           asyncio.open_unix_connection 与 socket.AF_UNIX 只许出现在 CC 传输文件 wake_push/claude_code.py。
#        ③ 指针模板 render 的五个形参与本机正文模板的七个形参分别核对。CC 传输往
#           socket 写的字节只来自 _write 的形参，_write 的帧是 frame_bytes(text) 的直接调用，text 在同一函数里
#           只由 text_for 赋值；Codex 传输命令里的正文是拉起子进程那个函数的形参，该函数只被直接调用，每处
#           调用传的都是本函数里只由 text_for 赋值的名字；指针模板与两个传输里不出现 content、sender、metadata、
#           mentions、name、base_name、task_id。
#        ④ CC 帧只有 frame_bytes 里的一个字典字面量，键恰为 type、message，message 的键恰为 content；
#           不用 dict()，不出现 from、from-mode、priority、msg_id、auth 字面量与 .key 结尾的字面量。
#        ⑤ 两个开关缺省值是模块级布尔字面量；入口与观测侧两个记录函数的第一条语句是开关判断；调传输前再判一次。
#        ⑥ 推送代码不 import threading/sched/multiprocessing/subprocess/concurrent，无 while 与 asyncio.sleep；
#           PUSH_CAPS 里每个上限（含两个传输的时限：CC 3 秒、Codex 20 秒）恰好定义一次、是数字字面量、
#           不超过上限。
#        ⑦ 水位写入只允许显式清零路由与回合观测的送达推进函数。
#        ⑧ src/aiteam/mcp/ 下不得 import 推送模块，不得出现开关接口路径。
#        ⑨ 两条 CLI 路径各限一个进程入口，不经 shell，stdin 接空。独立 Orca 仅按需调用固定的本机
#           show/read/send，发送一次模板生成的读信指针，单条指令等待上限 6 秒。原生队列参数在同一函数里只赋值一次，
#           六项列表字面量：程序、"queue"、"--thread"、线程 id、"--message"、正文（程序、线程 id、正文都不是
#           字面量）；文件里除文档字符串外没有以 --resume、--remote 开头的字面量；asyncio.timeout 用
#           QUEUE_TIMEOUT_SECONDS。
#        ⑪ 推送包从 SOURCE_SPECS 按来源取规格，其他位置禁止按来源分支。
#        边界：运行时拼出的模块路径与变量名看不见；同一条命令只要有一处受检的拉起，它经属性、
#        容器或别的模块转手的其余用途就不再追；剔除后又用 env.update(os.environ) 一类方法调用
#        补回也看不见。这些靠审查与读取被拉起进程初始环境的真子进程用例兜底（追不到任何拉起的
#        命令字符串会报红，不会漏）。──
if [ -f scripts/check_wake_push.py ]; then
  I26_OUT="$(python3 scripts/check_wake_push.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I26 "点名唤醒构造闸（${I26_OUT}）"
  else
    fail I26 "点名唤醒构造闸不过（API 继承会话凭据、推送入口或开关判断越界、推送代码起后台或越过上限）:
$I26_OUT"
  fi
else
  fail I26 "scripts/check_wake_push.py 缺失 —— 点名唤醒构造闸失去机检"
fi

# ── I27: 分发面不得出现内部称谓（事故: v1.13.1 把指代仓库所有者的三字内部称谓从 src/ 与
#        plugin/ 清零，v1.15.0 与 v1.15.1 发版扫描又各抓到一次回退，分别是 6 个文件 15 处与
#        5 个文件 10 处，含每个 agent 都会读到的工具描述与记忆 API 返回文案。根因是任务书与
#        决策 memo 里用这个称谓，agent 写注释和文案时照搬；既有机检都不查它，此前只能靠
#        发版前人工扫描）。
#        实现在 scripts/check_owner_title.py：src/ 与 plugin/ 下的跟踪文件与未被忽略的未跟踪
#        文件按字节扫原字与 \u 转义两种写法，命中打印「文件:行」，一律改为「用户」；脚本按码点
#        拼出这个词，原字与转义写法都不出现在脚本里。范围沿用 v1.13.1 的口径，scripts、tests、
#        docs 与 CLAUDE.md 里的旧出处不管；任务 0daeae48 起加上 .claude/（项目的 agent 槽位填充与
#        合成版随公开仓发布）。任一目录没有可扫描的文件即报红，免得范围失效时假绿。──
if [ -f scripts/check_owner_title.py ]; then
  I27_OUT="$(python3 scripts/check_owner_title.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I27 "分发面无内部称谓（${I27_OUT}）"
  else
    fail I27 "src/、plugin/ 或 .claude/ 出现指代仓库所有者的内部称谓，一律改为「用户」:
$I27_OUT"
  fi
else
  fail I27 "scripts/check_owner_title.py 缺失 —— 分发面内部称谓失去机检"
fi

# ── I28: Codex 现存安装副本只读对账（仓内源码更新不会自动更新用户安装副本）。
#        看 Codex home（CODEX_HOME，未设时为默认位置；aiteam paths 可查）；无副本显式 warn 跳过，不算已验证。
#        observer 目录按版本目录判（设计 docs/atomic-install-design.md §3.10，S8）：Hook 链的当前版本对
#        仓库这一版、版本目录对它的清单，根上入口桩按回执；平铺布局仍逐文件比。注册、回执里的退役项与
#        角色文件归 E13，I28 通过不能用于消除 E13 提示。旧 ai-team-os 目录保留扫描，
#        防止已退役镜像重新出现却无人看见；机检绝不同步或修改安装目录。
#        严重度是用户裁定（2026-10-16，任务 00a77472）：这里只警告。提交前门禁比的是
#        工作区，任何 Codex hook 改动在提交、安装之前都必然与已装副本不同，判红就只剩
#        「先把未审代码装进正在用的 Codex」和「带红提交」两条路。漂移与仅装侧照样打 warn
#        并带出整张对账表；严格版（漂移即红）是独立脚本的退出码 1，接在 os-release 的
#        用户生命周期验收（安装后、打 tag 前必须绿）与 /os-doctor。对账脚本自己崩掉
#        （退出码非 0 且没有汇总行）仍然判红，免得检查失效时假装只是警告。──
if [ -f scripts/check_codex_installed_hooks.py ]; then
  I28_OUT="$(python3 scripts/check_codex_installed_hooks.py 2>&1)"
  I28_RC=$?
  if [ "$I28_RC" -eq 0 ]; then
    case "$I28_OUT" in
      \[WARN\]*) warn I28 "$I28_OUT" ;;
      *) ok I28 "Codex 现存安装的 Hook 链与入口桩对账（不含注册与退役项）:
$I28_OUT" ;;
    esac
  elif [ "$I28_RC" -eq 1 ] && printf '%s\n' "$I28_OUT" | grep -q '^汇总: '; then
    warn I28 "Codex 现存安装副本与仓内基准不一致（只读报告，提交不拦；装完后用 python3 scripts/check_codex_installed_hooks.py 严格复核）:
$I28_OUT"
  else
    fail I28 "Codex 安装副本对账脚本异常退出（rc=${I28_RC}），I28 没有完成:
$I28_OUT"
  fi
else
  fail I28 "scripts/check_codex_installed_hooks.py 缺失 —— Codex 安装副本失去对账机检"
fi

# ── I29: Dashboard 英文文案不使用 em dash 标点。只扫 en.ts，零例外（缺失数据占位符
#        也用「-」）；中文不在本项范围。原字及 TS Unicode 转义均检查，范围缺失或空文件
#        也报红，防止扫描失效时假绿。──
if [ -f scripts/check_english_dashes.py ]; then
  I29_OUT="$(python3 scripts/check_english_dashes.py dashboard 2>&1)"
  if [ $? -eq 0 ]; then
    ok I29 "Dashboard 英文标点（${I29_OUT}）"
  else
    fail I29 "Dashboard 英文文案出现 em dash 标点或检查范围不可读:
$I29_OUT"
  fi
else
  fail I29 "scripts/check_english_dashes.py 缺失 —— Dashboard 英文标点失去机检"
fi

# ── I29b: 英文 README、docs/ 英文指南与 CHANGELOG 不使用 em dash 标点（任务 070c1677、d8fe3f0b）。
#        README.md 与六份指南全文；CHANGELOG.md 只查 1.18.2 段之前的部分：1.18.2 及更早的段保持已发布
#        的原文，发版核对会逐字节对照 GitHub Release 正文。中文版不在本项范围。──
if [ -f scripts/check_english_dashes.py ]; then
  I29B_OUT="$(python3 scripts/check_english_dashes.py docs 2>&1)"
  if [ $? -eq 0 ]; then
    ok I29b "英文文档标点（${I29B_OUT}）"
  else
    fail I29b "英文 README、指南或 CHANGELOG 出现 em dash 标点，或检查范围不可读:
$I29B_OUT"
  fi
else
  fail I29b "scripts/check_english_dashes.py 缺失 —— 英文文档标点失去机检"
fi

# ── I30: 宿主/数据目录路径只许在 hook_core.py 拼写（事故: 2026-10-22 外部工具把 Claude 配置目录
#        整体搬走，库离家、MCP 落错配置、orphan 误报；任务 5160c89c / b7d973fd）。
#        规格见 docs/config-dir-compat-design.md §8，实现在 scripts/check_data_paths.py：
#        src/aiteam、plugin、scripts 的 *.py 与 install.py，plugin 的命令与技能 Markdown、本仓库项目级技能
#        （.claude/skills）的 Markdown，scripts/*.sh；三份 hook_core.py 是允许名单（各自命中数相等且每份不超过 5 行）。
#        直接读 CODEX_HOME / CLAUDE_CONFIG_DIR / AITEAM_DATA_DIR 也算一次（任务 f0c5a056）。
#        名单外命中数是棘轮：大于 I30_MAX 判红，小于则警告并要求把 I30_MAX 降到实际数，
#        等于才绿；每批合入时降，全部改完后为 0。扫描范围缺失或路径段文件缺失判红。──
I30_MAX=26
if [ -f scripts/check_data_paths.py ]; then
  I30_OUT="$(python3 scripts/check_data_paths.py --max "$I30_MAX" 2>&1)"
  I30_RC=$?
  case "$I30_RC" in
    0) ok I30 "宿主/数据目录路径只在 hook_core.py 拼写（${I30_OUT}）" ;;
    3) warn I30 "$I30_OUT" ;;
    *) fail I30 "宿主/数据目录路径出现在 hook_core.py 之外或扫描失效（改用 aiteam.paths / hook_core 路径段）:
$I30_OUT" ;;
  esac
else
  fail I30 "scripts/check_data_paths.py 缺失 —— 路径单一拼写失去机检"
fi

# ── I30b: 客户端访问 API 的回环地址只在 hook_core 路径段拼写（事故: Windows 把 localhost 先解析成
#        ::1，API 只听 127.0.0.1，每次调用先等约 2 秒被拒；设计文档 atomic-install-design §8 第 32 条）。
#        实现在 scripts/check_api_address.py，扫描范围同 I30：三份 hook_core 各有且只有一行
#        API_HOST = "127.0.0.1"、路径段里不拼回环 URL；离开 hook_core 也要能跑的 send_event 与
#        user_notice 各留一份钉值的兜底（每份至多 1 行）；其余回环 URL 字面量（Dashboard 开发服务器
#        的源地址除外）是棘轮，规则同 I30。请求 API 一律经路径段的 open_api / api_opener（回环直连，
#        不走环境里的代理：NO_PROXY=localhost 盖不住 127.0.0.1，Codex 审查实锤）；hook_core 之外
#        直接调 urlopen / build_opener 的行是第二个棘轮，现存的是缺 hook_core 时的降级分支（含 hook_delivery）、
#        send_event 的兜底，以及本来就不走代理的 opener（ProxyHandler({})）和一个维护脚本。──
I30B_MAX=5
I30B_OPENS_MAX=23
if [ -f scripts/check_api_address.py ]; then
  I30B_OUT="$(python3 scripts/check_api_address.py --max "$I30B_MAX" --max-opens "$I30B_OPENS_MAX" 2>&1)"
  I30B_RC=$?
  case "$I30B_RC" in
    0) ok I30b "API 回环地址只在 hook_core 拼写（${I30B_OUT}）" ;;
    3) warn I30b "$I30B_OUT" ;;
    *) fail I30b "API 回环地址或请求出现在 hook_core 之外，或扫描失效（改用 aiteam.paths 的 api_url_for / API_HOST / open_api）:
$I30B_OUT" ;;
  esac
else
  fail I30b "scripts/check_api_address.py 缺失 —— API 回环地址单一拼写失去机检"
fi

# ── I31: 每条 API 路由标注同步面（多机同步按面分流请求：共享面的写去中心，会话面的写留在
#        发生的那台机器，本机面从不出进程。没标注的路由无从分流，而一个没人分类的新路由会
#        在加进未标注模块的那天悄悄沿用别人的默认值）。实现在 scripts/check_route_surfaces.py：
#        沿 api_router 实际引入的每个路由器逐个解析（ROUTERS 以外引入的也看得见），create_app 自加
#        的路由与挂载按 app.py 的语法核对（I26 不许 API 包以外 import 它，第二个 include_router 或
#        add_*route 一律算未标注）；模块常量 ROUTE_SURFACE 是默认，@route_surface 逐条覆盖。
#        建好的完整应用（含 FastAPI 文档路由）由 tests/unit/sync/test_surface.py 按同一规则核对。
#        未标注数是棘轮：大于 I31_MAX 判红，小于则警告并要求降到实际数，等于才绿；现为 0。
#        另一条不走棘轮：共享面的 DELETE 不得 offline_ok（删除与并发修改不可交换，只在中心在线执行）。
#        可离线的共享面写路由数是第二个棘轮 I31_OFFLINE_WRITES：它们承诺「ID 可重现、重放幂等」，
#        往默认 offline_ok 的模块里加写路由会悄悄做出这个承诺，数一变就要有人有意改这个数。──
I31_MAX=0
I31_OFFLINE_WRITES=30
if [ -f scripts/check_route_surfaces.py ]; then
  I31_OUT="$(python3 scripts/check_route_surfaces.py --max "$I31_MAX" --offline-writes "$I31_OFFLINE_WRITES" 2>&1)"
  I31_RC=$?
  case "$I31_RC" in
    0) ok I31 "API 路由全部标注同步面（${I31_OUT}）" ;;
    3) warn I31 "$I31_OUT" ;;
    *) fail I31 "API 路由未标注同步面、共享面删除被标为可离线，或扫描失效:
$I31_OUT" ;;
  esac
else
  fail I31 "scripts/check_route_surfaces.py 缺失 —— 路由同步面失去机检"
fi

# ── I32: 每张同步表都有变更触发器（多机同步靠 SQLite 触发器得知哪些行变了；某张同步表少了
#        触发器，写入照常成功，另一台机器却永远收不到这次改动，没有任何报错）。实现在
#        scripts/check_sync_triggers.py：ORM 侧全部表恰好归入 session/shared/local/dead/sync
#        之一，不同步的要写理由，同步表要有记变更的键（主键或 SYNC_KEYS）并挂 OriginNodeMixin，
#        别的表不许有 origin_node；init_db 新建的库与「同步出现之前」形态的库升级后，每张同步表
#        恰有三个触发器且 SQL 与代码生成的一致、其余表没有，时钟视图在，origin_node 列恰在同步
#        表上；src/aiteam 里不许用 REPLACE 写同步表（被顶掉的旧行不触发删除触发器）。本机实库
#        只读检查、只警告（API 以本代码重启后由启动迁移补齐）；--db 指定库时按红线判。──
if [ -f scripts/check_sync_triggers.py ]; then
  I32_OUT="$(python3 scripts/check_sync_triggers.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I32 "同步表变更触发器（$(echo "$I32_OUT" | tail -1)）"
    echo "$I32_OUT" | grep '^⚠️' || true
  else
    fail I32 "同步表缺变更触发器、表未分组，或 origin_node 列错位:
$I32_OUT"
  fi
else
  fail I32 "scripts/check_sync_triggers.py 缺失 —— 同步表触发器失去机检"
fi

# ── I33: 工作流资产备份的三条底线（src/aiteam/assets）。① OS 自己装的文件由 plugin/ 推导、
#        不许手写名单：手写名单漏掉一个新模板，它就被当成用户资产备份走，恢复时盖掉新版本；
#        机检用生产构造器跑一份加了探针模板、删了一个真模板的 plugin/ 副本，两处变化都得跟上，
#        且包内不许出现模板名字面量。② 拒绝表每条规则都拦得住自己的样例路径，且分类器把样例
#        判为不受管：拒绝规则漏判就是把登录态传上去；没样例的规则等于没检查，同样判红。
#        ③ 包内不许定时器、线程、后台任务与 sleep：触发只来自 hook 事件与显式调用（无后台守护）。
#        实现在 scripts/check_workflow_assets.py。──
if [ -f scripts/check_workflow_assets.py ]; then
  I33_OUT="$(python3 scripts/check_workflow_assets.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I33 "工作流资产备份（${I33_OUT}）"
  else
    fail I33 "工作流资产备份底线被破：
$I33_OUT"
  fi
else
  fail I33 "scripts/check_workflow_assets.py 缺失 —— 工作流资产备份失去机检"
fi

# ── I34: 会话启动不取团队列表（事故: 启动简报逐个列出所有项目的活跃团队名 session-<id>，接手的
#        会话拿它做不了任何事，还把别的项目有哪些会话在线告诉了当前会话；为它每次启动要把全部团队
#        拉 2 到 3 次。2026-11-25 维护者裁定整段删除、不留数量，探活改走 /api/health；任务 f6f3e59d，
#        设计见 docs/session-brief-slim-design.md §4.4）。会话启动 hook（Claude Code 两份副本与
#        Codex 的启动入口）的字符串字面量里不得出现 /api/teams：不取，也就渲染不出来。
#        边界：运行时拼出来的路径看不见，靠审查。──
I34_OUT="$(python3 - <<'EOF'
import ast, sys

START_HOOKS = ("plugin/hooks/session_bootstrap.py", "src/aiteam/hooks/session_bootstrap.py",
               "plugin/harness/codex/hooks/session_bootstrap_codex.py")
problems = []
for path in START_HOOKS:
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    except (OSError, SyntaxError, UnicodeError) as exc:
        problems.append(f"{path}: 读不了或解析失败（{exc}）")
        continue
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/api/teams" in node.value:
            problems.append(f"{path}:{node.lineno}: 会话启动取了团队列表（{node.value[:60]!r}）")
if problems:
    print("\n".join(problems))
    sys.exit(1)
print(f"{len(START_HOOKS)} 个会话启动 hook 不取 /api/teams")
EOF
)"
if [ $? -eq 0 ]; then
  ok I34 "会话启动不取团队列表（${I34_OUT}）"
else
  fail I34 "会话启动 hook 又在取团队列表（启动简报不再列团队，探活用 /api/health）:
$I34_OUT"
fi

# ── I35: 分发 agent 模板由模板源合成（任务 0daeae48）。plugin/agents 里带槽位的模板是
#        plugin/agent-templates 按默认内容合成的产物：手改分发版下次生成就丢，改了模板源没重新
#        生成就发不出去。builder 与 reviewer 的「代码健康」段逐字相同（两份审同一把尺）。槽位 id
#        是各项目填充文件依赖的接口：只增不删，改名登记别名，删除是减法。
#        实现在 scripts/check_agent_templates.py dist。──
if [ -f scripts/check_agent_templates.py ]; then
  I35_OUT="$(python3 scripts/check_agent_templates.py dist 2>&1)"
  if [ $? -eq 0 ]; then
    ok I35 "分发 agent 模板（${I35_OUT}）"
  else
    fail I35 "分发 agent 模板与模板源漂移、共用段分叉或冻结槽位丢失:
$I35_OUT"
  fi
else
  fail I35 "scripts/check_agent_templates.py 缺失 —— 分发模板与模板源的一致性失去机检"
fi

# ── I36: 模板账本覆盖在发字节（任务 0daeae48）。plugin/config/agent-template-ledger.json 记着
#        plugin/agents 每个文件发布过的每个版本，安装器据此只动能证明是 OS 原样字节的已装副本，
#        用户改过的保留。在发文件的当前字节不在账本里，装上去之后下一次更新就认不出它。
#        实现在 scripts/check_agent_templates.py ledger。──
if [ -f scripts/check_agent_templates.py ]; then
  I36_OUT="$(python3 scripts/check_agent_templates.py ledger 2>&1)"
  if [ $? -eq 0 ]; then
    ok I36 "模板账本（${I36_OUT}）"
  else
    fail I36 "模板账本没覆盖在发字节，或在发与退役分组错乱:
$I36_OUT"
  fi
else
  fail I36 "scripts/check_agent_templates.py 缺失 —— 模板账本失去机检"
fi

# ── I36b: 资产账本覆盖在发字节（任务 a5d5709a，设计 D6）。plugin/config/asset-ledger.json 记着
#        技能、命令与 loop.md 每个文件发布过的每个版本，安装器与卸载器据此只动能证明是 OS 原样字节
#        的已装副本，用户改过的、链接处的保留并点名。生成文件不是最新就红。
#        实现在 scripts/check_agent_templates.py assets。──
if [ -f scripts/check_agent_templates.py ]; then
  I36B_OUT="$(python3 scripts/check_agent_templates.py assets 2>&1)"
  if [ $? -eq 0 ]; then
    ok I36b "资产账本（${I36B_OUT}）"
  else
    fail I36b "资产账本没覆盖在发字节，或在发与退役分组错乱（运行 python3 scripts/gen_agent_templates.py）:
$I36B_OUT"
  fi
else
  fail I36b "scripts/check_agent_templates.py 缺失 —— 资产账本失去机检"
fi

# ── I37: 模板来源、受管文件的状态与写入只有一个判定者（任务 0daeae48，设计 §10.4）。模板在哪由
#        agent_template_ledger.shipped_tree 回答（agent_template_registry.shipped 为运行中的包选树），
#        受管目录里单个文件是什么状态由 managed_paths.inspect 与 copy_state 回答，写删只经 managed_paths。
#        事故形态：同一个悬空目录链接，一个入口读成「不存在」，另一个读成「用户的」；面板保存写穿链接。
#        是棘轮，不证明完整：审查或使用中发现一处漏网就加一处判据。扫整棵树的 Python 文件，抽象模块之外
#        出现链接与状态原语、模板来源名，或在引用了配置目录、Codex home、项目 agents 路径函数的模块里
#        （及经参数收到受管路径的别的模块的函数里）出现写原语，判红；别名、绑定到变量的字符串、getattr、
#        按路径加载的模块都算。豁免按类别写明原因与任务号，备选项不再命中即红，只减不增。
#        §10.4 的入口清单由本扫描生成，与文档不同也判红。实现在 scripts/check_single_judge.py。──
if [ -f scripts/check_single_judge.py ]; then
  I37_OUT="$(python3 scripts/check_single_judge.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I37 "模板来源、文件状态与写入唯一判定者（${I37_OUT}）"
  else
    fail I37 "抽象模块之外另有判定者或写入者，豁免表或入口清单过期:
$I37_OUT"
  fi
else
  fail I37 "scripts/check_single_judge.py 缺失 —— 唯一判定者失去机检"
fi

# ── I38: 会话记录只有一个属主（任务 96b711b2，设计 docs/session-brief-slim-design.md §10.3）。记录
#        （brief-state/）与升级时读入的 v1.17.1 启动欠账（start-owed/）只在 user_notice.py 的会话记录
#        一节里命名、拼路径、读写；入口只调这一节的公开函数（begin_start、begin_prompt、decide、
#        settle、finish 等）。事故形态：v5 之前各入口自己拼记录路径、自己改字段，同一份记录有多个写者，
#        换代与送达互相抹掉。user_notice.py 三份之外出现这两个目录名，或经 user_notice 模块够到这一节的
#        私有名字（属性、getattr、from-import），判红。是棘轮：评审里发现别的绑定形态就加一条判据。
#        实现在 scripts/check_session_record.py。──
if [ -f scripts/check_session_record.py ]; then
  I38_OUT="$(python3 scripts/check_session_record.py 2>&1)"
  if [ $? -eq 0 ]; then
    ok I38 "会话记录唯一属主（${I38_OUT}）"
  else
    fail I38 "user_notice.py 之外拼了会话记录的路径，或够到记录一节的私有名字:
$I38_OUT"
  fi
else
  fail I38 "scripts/check_session_record.py 缺失 —— 会话记录失去机检"
fi

# ── I39: 测试 id 长度上限（事故: 一个参数 b"x"*65537 渲染出 65,627 字符的测试 id，-v 下这一行撑断
#        GitHub Actions 的日志流，此后所有失败都看不见；CLAUDE.md「大参数必须显式给 id」）。上限与判定
#        只在 tests/id_length_guard.py：收集阶段超长即判收集错误，每次跑 pytest（含 xdist、CI）都生效，
#        长 id 本身不会被打印。这里收集一遍全部测试，提交前就抓到只跑了部分测试时漏掉的。──
I39_OUT="$(python3 -m pytest --collect-only -q -p no:cacheprovider tests/ 2>&1)"
if [ $? -eq 0 ]; then
  ok I39 "测试 id 长度（$(printf '%s\n' "$I39_OUT" | grep -E '^[0-9]+ tests? collected' | tail -1)）"
else
  fail I39 "收集失败：测试 id 超长（给大参数显式 id）或别的收集错误:
$(printf '%s\n' "$I39_OUT" | grep -E '^(ERROR|_{3,} ERROR|  [0-9]+ chars: |test id longer)' | head -20)"
fi

# ── I40: 提交说明带任务号（维护者 12-08 治理裁定第 21 项；事故: 一次合并没写任务号，三条任务的
#        状态与代码对不上）。只提示，不改退出码：外部贡献、纯文档提交照常放行，合并提交与
#        release:、chore: 提交豁免。看的是还没推到任何远端跟踪分支的提交；判定只在
#        scripts/commit_task_ids.py，发版清单「收尾对账」用同一份判定再列一次。──
I40_OUT="$(python3 scripts/commit_task_ids.py 2>&1)"
case $? in
  0) ok I40 "未推送的提交都带任务号" ;;
  1) warn I40 "未推送的提交里有说明没带任务号的（只提示，不拦；有对应任务就在说明里写上 8 位任务号）:
$(printf '%s\n' "$I40_OUT" | head -20)" ;;
  *) warn I40 "无法判断哪些提交未推送，跳过: $I40_OUT" ;;
esac

# ── I41: 仅显式本机请求可以按固定参数开新窗口，推送、hook、对端面不能启动会话。──
I41_OUT="$(python3 scripts/check_session_launch.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I41 "$I41_OUT"
else
  fail I41 "$I41_OUT"
fi

# ── I42: 迁移代码与结构代号同步（任务 b521604d，设计 docs/shared-local-service-design.md 4.7）。库记下打开过它的
#        最高结构代号，读不到这一代的代码拒绝在它上面启动；这道闸只在「旧代码处理不了的迁移改动都抬了代号」时才
#        护得住人。scripts/schema_generation.json 记着迁移相关代码的摘要与记录时的代号，两者有一个单独变了就判红：
#        改了迁移要先判断旧代码能不能处理，能就不动代号，不能就加一，两种都带理由重新记录。能读的最高代号只能
#        等于本代码的代号或比它大 1（任务 e689f6c2：先发会读的版本，下一版再写）。摘要不含注释、文档串
#        与空白；覆盖范围与判定在 scripts/check_schema_generation.py。──
I42_OUT="$(python3 scripts/check_schema_generation.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I42 "$I42_OUT"
else
  fail I42 "迁移相关代码与结构代号不同步:
$I42_OUT"
fi

# ── I43: 同库第二个 API 不写库（任务 b521604d，设计 4.3；事故: 抢端口失败的进程在绑定前已跑完启动初始化，
#        把活跃 Leader 从 busy 改成 waiting，M3 演练实录）。API 进程启动的第一步是取数据库旁的服务锁，取不到就
#        退出。这里在临时目录建库、按在跑的服务那样持锁，再用真实命令起第二个 API：它必须自行退出、说明库已有
#        服务，库文件与 WAL 逐字节不变。实现在 scripts/check_service_lock.py。──
I43_OUT="$(python3 scripts/check_service_lock.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I43 "$I43_OUT"
else
  fail I43 "同库第二个 API 写了库、没有退出，或没说明原因:
$I43_OUT"
fi

# ── I44: REST 接口与接口代号同步（任务 b521604d，设计 docs/shared-local-service-design.md 4.6）。别的安装的 hook、
#        MCP、CLI 在请求头里报自己的接口代号，服务拒绝窗口之外的客户端；这道闸只在「旧客户端处理不了的接口改动都
#        抬了代号」时才护得住人。scripts/api_contract.json 记着路由声明的接口形状（参数、请求体与 2xx 应答的字段、
#        媒体类型与映射的值；返回裸 dict 的路由经 contract.declared_answer 声明跨版本必读的字段）与记录时的代号
#        窗口：纯新增要重新记录；删了、改了已有的、新增必填、收紧请求或放宽应答，要先把 API_CONTRACT 加一才记得
#        进去；客户端逐值识别的应答取值（types.CLOSED_VALUES）加值也算不兼容；健康检查与关停对每一代客户端都要
#        答，不许不兼容改动。判定在 scripts/check_api_contract.py。──
I44_OUT="$(python3 scripts/check_api_contract.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I44 "$I44_OUT"
else
  fail I44 "REST 接口与接口代号不同步:
$I44_OUT"
fi

# ── I45: 中英 CHANGELOG 互为镜像（事故: 中文版从 1.9.0 起停更六版，1.10.0 到 1.11.1，07-30 才回补；用户 07-30
#        裁定中文版是全译镜像）。逐段比版本段集合与顺序（[Unreleased] 对 [未发布]）、标题日期、各小节顺序与每节的
#        顶层条目数；意思是否一致由发版预演判断，不在这里。实现在 scripts/check_changelog_mirror.py。──
I45_OUT="$(python3 scripts/check_changelog_mirror.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I45 "$I45_OUT"
else
  fail I45 "中文 CHANGELOG 没有镜像英文版:
$I45_OUT"
fi

# ── I46: 发版人审里三条可以机检的（任务 e48174ca）：MCP 服务的启动方式在 plugin/.mcp.json、.mcp.json.example 与
#        install.py 的两处登记里一致（服务名、模块参数、环境变量名；解释器可以不同）；不随发版改的这三个文件不内嵌
#        包版本号；技能目录名与 agent、命令文件名等于 frontmatter 的 name。实现在 scripts/check_release_surfaces.py。──
I46_OUT="$(python3 scripts/check_release_surfaces.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I46 "MCP 启动方式、版本号与 frontmatter 名一致"
else
  fail I46 "发版面不一致:
$I46_OUT"
fi

# ── I47: 压缩内容的预置字典按编号只增不改（任务 e689f6c2）。压缩后的每个值只记字典编号，要靠同一份字节才读得回来；
#        改一个字节、换编号或删掉，之前用它写下的内容就再也读不出来，而那些内容只此一份。摘要记在
#        scripts/compressed_text_dictionaries.json，记录自己也与它在 git 里的各个版本对照。
#        实现在 scripts/check_compressed_text.py。──
I47_OUT="$(python3 scripts/check_compressed_text.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I47 "$I47_OUT"
else
  fail I47 "压缩内容的预置字典变了:
$I47_OUT"
fi

# ── I48: 由 Claude Code 直接投递的 hook，每个入口路径在服务端都有 POST 路由（任务 50359b93，设计
#        docs/architecture-optimization-design.md §3.2）。命令 hook 指错脚本会当场报错；http hook 指错路径只会得到
#        404，工具照常放行，事件静默丢失。登记表是 aiteam.hooks.http_hooks，路由从 api_router 读。插件的静态
#        hooks.json 不许放 http 项：它不知道本机地址，且与 settings.json 里的同一项不去重。
#        实现在 scripts/check_http_hooks.py。──
I48_OUT="$(PYTHONPATH=src python3 scripts/check_http_hooks.py 2>&1)"
if [ $? -eq 0 ]; then
  ok I48 "$I48_OUT"
else
  fail I48 "http hook 的入口与服务端路由对不上:
$I48_OUT"
fi

echo
if [ "$FAIL" -eq 1 ]; then
  echo "结论: ❌ 存在红线违规，禁止提交/发布。修复后重跑 bash scripts/check_invariants.sh"
  exit 1
fi
echo "结论: ✅ 全部不变量通过"
