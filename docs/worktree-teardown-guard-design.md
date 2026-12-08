# Worktree 拆除守卫（S4）设计

S4 回答一个问题：**这条 Bash 命令执行之后，会不会有工作再也找不回来？** 会，或者判不出，就在 PreToolUse 拦下（exit 2）；不会，就放行，必要时附一条提醒。

本文是 S4 的规格来源。代码在 `src/aiteam/hooks/shell_lexer.py`（命令行的词法，与这一行归哪个守卫）、`src/aiteam/hooks/workflow_reminder.py`（读命令行）与 `src/aiteam/hooks/teardown_guard.py`（评估），`plugin/hooks/` 下同名副本逐字节一致（I1）。测试在 `tests/test_workflow_reminder.py`、`tests/unit/hooks/test_teardown_guard.py`、`tests/unit/test_workflow_reminder_latency.py`。

修订记录：2026-08-14 判据改为可达性；2026-11-28 同行字面量赋值（任务 3adfedf9）；2026-11-29 放宽与封堵假放行（任务 8fd94cd7，维护者裁定 D1–D8，本文 §3–§6 的大部分内容来自这一轮），同日按交叉审查返修六轮（重定向贴连、唯一后缀、按仓库合并探测、清单换行、循环体内与循环之后分开判定、D4 强删形态与按执行位置判 HEAD、命令名跳过前缀赋值；第四轮把词的还原、命令词归一、变量已知性、快速路径前提各收成一个函数；第五轮补执行目录不存在或由本行新建、子模块、包装改目录对所有命令生效、算术赋值；第六轮补 `$PWD`、统一期限、git 子命令选项、C 风格 for；终审返修补进程级看门狗与 cd 的唯一读法；之后把执行位置收成操作符语义、效果表与默认结论，把包装、执行器、`find -exec`、`sh -c` 与 eval 收成一张执行器表，见 §3.5）；2026-11-30 词法补拆词与 heredoc（维护者裁定：不带引号的已知值按 shell 语义拆词，heredoc 交给 shell 时正文按执行器递归读；拆词按 bash 与 zsh 两种读法，见 §3.5 表四）；同日按第三次交叉复核返修（读法是整趟 walk 的参数，`&` 与管道末段也按读法读，S4、S5 在每一遍上各自判定后取更严的；操作符只在 `_Walk._join` 读；git 自己的全局选项收成表二的一行；交出去的脚本渠道收成一张清单，命令替换与进程替换按子 shell 读；值为空的展开不产生词，见 §3.5）。2026-12-07 按写法读命令行的词法与「这一行归哪个守卫」拆进 `shell_lexer.py`，看门狗在脚本载完之前与主流程问同一个判断；S4 超时拦截写明判为拆除的依据；0 字节的新文件不算待保护内容（任务 a13520b9，§4.0、§4.2）；同日第二轮审查后补：`git worktree` 的动作与 `git branch`、`git update-ref` 的选项是运行期值时也归 S4，执行器交给 rm 的目标按喂它的那一段认两个容器（§3.4），读不了的行按行里的词归守卫、64 KB 上限移到读之前、判断有读取上限（§4.0），`shell_lexer.py` 只经公开名字使用；同日第三轮审查后补：执行器交给 rm 的参数一律算运行期参数（§3.4），读命令行改为线性、读取上限在读之前计费，主流程重读时读不了的行照看门狗的口径答复（§4.0），语法状态与读取上限留在 `shell_lexer.py` 内部（`Syntax`）。

## 1. 管什么、不管什么

拆除动作四类：

| 写法 | 拆掉什么 |
|---|---|
| `git worktree remove [-f] <路径>…` | worktree 目录 |
| `rm -r` / `rm -rf` / `rm --recursive` | 链接 worktree（`.git` 是文件）、worktree 容器目录及其中每个 worktree、包含容器的上级目录 |
| `git branch -d/-D/--delete [-r]` | 本地分支或远端跟踪引用 |
| `git update-ref -d refs/…` | 任意引用 |

不管：`python -c shutil.rmtree`、脚本文件里的删除、管道另一头的程序。S4 防的是失手，不是对抗。

职责划分：

- `shell_lexer.py` 按写法读命令行（表三、表四：词、重定向、heredoc、执行器交出去的命令与脚本），并判这一行归哪个守卫（`guards_due`，§4.0）。只用标准库，不导入 hook 的其他部分：`workflow_reminder.py` 在武装看门狗之前载入它，walk 在它之上展开同一行的赋值、跟踪执行位置。
- `workflow_reminder.py` 读命令行，产出计划：要评估的目录（`teardowns`）、要删的引用（`deletions`）、读不出的拆除目标（`undetermined`，每条都拦）。读命令行的那一遍（`_readings`）与 S5 共用。
- `teardown_guard.py` 拿到计划，用调用方注入的只读 git 执行器与截止时间评估，返回判定。它不读命令行，不退出进程。
- 评估模块加载失败或评估中抛异常：只要计划里有拆除目标就拦（判不出按拦处理）。

## 2. 判据：可达性

问的是「拆完之后，有没有 commit 不再被任何分支、远端跟踪引用或 tag 到达」，不问「有没有合进默认分支」（后者在长期特性分支上曾误报 810 倍）。

不对称原则：误放会静默、不可逆地丢工作；误拦只多一次人工确认。所以 git 不可用、超时、探测失败、目标读不出，一律按拦处理。唯一的例外是目标与 git 毫无关系（没有 `.git`，git 也说不是工作区）。

同一行删多个引用时，排除集合是**整行要删的全部引用**的并集（`git branch -D a a-backup` 不能互相作证）。引用名比较做大小写与 Unicode 归一（APFS 上 `-D wf_case` 实际删的是 `Wf_Case`），归一只会多排除、多拦。

## 3. 读命令行

### 3.1 基本规则

- 逐词读，不按写法逐条写正则：`-` 开头是选项，`--` 之后全是操作数，每个操作数都看。
- 词的还原只有一处（`_split_words`）：按 POSIX 规则处理反斜杠转义与单双引号，同时给出原样与还原后两种形式，所有位置（含 `-C` 的取值）都经它，`-C /a\ b` 就是带空格的路径。已知值的展开与拆词也只在这里（§3.5 表四），heredoc 只在 `_rewrite_heredocs` 一处识别。波浪号只认 `~` 与 `~/…`；`~+`、`~-`、`~user` 依赖 shell 状态或别的用户，按判不出。
- 重定向不是操作数：`2>&1`、`>/dev/null`、`> 文件`、`&>文件`、`>|文件`、`<<<"串"` 连同目标一起去掉。shell 在未加引号的 `<`、`>` 处断词，所以贴在操作数上的重定向（`dir>/dev/null`、`"dir">x`、`dir&>x`）先从词里剥开；只有紧挨着的纯数字是描述符（`2>`）。`>|` 是重定向，不是管道。重定向在识别任何东西之前从整条简单命令里移除，不论站在哪里（`git >"/dev/null" worktree remove x` 就是 `git worktree remove x`），目标带引号也一样；运算符本身加了引号的不算重定向。`<( … )`、`>( … )` 是进程替换，不是重定向（§3.5 脚本渠道）。here-string 与 heredoc 只有在描述符 0 上（不写描述符，或写 `0`）才是这条命令的标准输入。
- 命令词只有一个读法（`runs_of`，读 §3.5 表三的执行器表）：依次跳过保留字（`then`、`do`、`else`、`elif`、`!`、`{`、`(`）与前缀赋值（`IFS= read`），遇到执行器就按表读到它交出去的命令，才认命令名；几类可以交替出现。`cd`、赋值类内建、子 shell 的 `(` 是否站在命令词位置（`then time ( … )`：`time` 的命令还没来）、S5 的切分支判断、会在看不见处改变量的命令（`_rebinds`：eval、read、source 与 `.`、`printf -v` 等，只算在本 shell 跑的；管道里在子 shell 跑的段、后台命令里的不算，表一）、循环体里的 break/continue 都经它；参数位置上的词不是命令（`git add .` 的 `.` 不是 source）。前缀赋值随它交出去的命令一起记下（`Run.assigns`，`GIT_DIR=… git`、`env GIT_DIR=… git` 都算）。`env -C <目录>`、`sudo -D <目录>` 让其后的命令在那个目录执行。
- 任一操作数要到运行时才有值（变量、命令替换、`find -exec` 的 `{}`），整条拆除判不出，拦。旧版只要旁边有一个能用的操作数（哪怕是 `2>&1`）就跳过运行期操作数，21 天里 4 条命令因此未经评估就执行。
- 命令所在目录要到运行时才确定（`cd "$X" &&`、`git -C "$X"`、复合结构里的 `cd`）时：相对路径的 worktree、该目录里的分支删除与引用删除都判不出，拦；绝对路径的 worktree 不受影响。
- `&&`、`||`、`|` 之后换行，下一行仍是这个运算符的右侧（与 shell 一致）。
- 执行目录（cwd、`-C`、`env -C`、`cd` 之后）在评估时不存在，或由本行前面的命令新建（`git worktree add/clone/init`、`mkdir` 的目标；`mv`、`cp`、`ln` 的目标是已存在的目录时，新建的是其中每个来源同名的条目，否则是目标本身），判定只有一个函数（`_place_of`），S4 与 S5 读同一个结论（判不出的原因、本行新建与否、cd 失败时会不会落回原目录），各自施加策略：
  - S4：在那里的分支删除、引用删除、相对路径的 worktree 都判不出，拦，也不按「不是仓库」「目标不存在」放行（不论是不是本行新建）。
  - S5：评估时不存在的目录，提交硬拦（「目标仓库判不出」）：cd 失败后，`;` 或换行之后的提交落在原来的目录，字面量与已知值一样。本行新建、且只经 `&&` 链到达（cd 或 `-C`）的位置：git 从最近的已存在上级目录往上找仓库，提交落在那个仓库，按它判定认领；S5 的认领挂在 checkout 根上，评估时还不存在的 checkout 根不可能带着认领：同一条 `&&` 链里先在这个位置（或它的上级新目录）执行了创建 checkout 根的 git 子命令（`init`、`clone` 的目标目录、`worktree add` 的目标路径，§3.5 表下的那一张表），提交落在这个新根上，放行、不记认领。目录已存在、本行又对它做了新建类操作（`mkdir -p`、`git init`），照现状判定。只有超时本身降级成提示（任务 3adfedf9 裁定 D4），判不出不降级。
  - 一旦判不出，之后都判不出：`;` 或换行之后再接相对 cd（`cd missing; cd ..`），前一个 cd 的失败会被掩盖，shell 其实在原目录的上一级。所以 cd 链（自上一个绝对路径的 cd 起，每个 `&&` 链已结束的 cd 目标）上任何一处在评估时不存在，之后的执行位置都判不出（S4 与 S5 都是），相对的 `-C` 同样；绝对路径的 cd 或 `-C` 从头算。
  - rm 的相对操作数只在目录不存在时判不出（已存在的目录照现状读）。
- 改变目录的包装（`env -C`、`cd`、子 shell 里的 `cd`）对 git 与 rm 一视同仁，都经同一个函数定执行目录。目录写成变量（`env -C "$X"`、`cd "$X"`）时一律判不出：rm 的字面相对操作数也拦。
- `cd` 只有一种读法（`_cd_destination`），S4 与 S5 共用：
  - 裸 `cd` 去 `$HOME`，同 `cd ~`；
  - `cd -` 回到 `$OLDPWD`，要到运行时才知道是哪里；
  - 目标的值本行不知道时（本行不认识的变量、命令替换、`~user`），之后的执行位置一律判不出（S4 拦，S5 硬拦，不降级成提示）；
  - 值本行知道的变量（同一行的字面量赋值、字面量 for 循环）与字面量同等对待：相对值按当时跟踪到的执行位置解析。`cd <值> && X` 里 X 的位置就是目标，因为 cd 失败时 `&&` 链会短路；`;` 或换行之后与字面量相同：目标在评估时存在就按 cd 成功读，不存在就按下面「执行目录不存在」的规则处理（git 判不出、S5 硬拦，rm 的情形见 §7.1 第 4 条）；
  - `env cd`、`nohup cd`、`exec cd` 跑的是外部程序（macOS 有 /usr/bin/cd），shell 的目录不变；`command cd`、`builtin cd`、`time cd` 是真正的 cd；`command -v cd` 只查 cd 是什么，什么也不跑。
- `$PWD` 跟着 walker 当前所在的目录展开；位置判不出，或本行可能改写过 PWD（赋值、`printf -v`、`read`、`eval` 等）时不展开，按运行期值处理。
- git 子命令自己的选项在识别动作词之前统一跳过（`submodule -q update`、`worktree --quiet …`），所有判断「这是不是 worktree remove / submodule update」的地方都经同一个函数。
- 括号或复合语法关键词不成对的一行，拆除目标判不出，拦。

### 3.2 变量

同一行里赋了字面量的变量按字面量读（`W=/abs; git worktree remove "$W"`），空值（`O=`、`O=""`）也是字面量。字面量不限绝对路径（D5）：相对路径在使用处按当时的目录解析，与 shell 一致，`cd` 的目标也一样（§3.1）。不带引号的展开怎样拆词、怎样通配，见 §3.5 表四。

只有纯 `VAR=字面量`，以及不带选项的 `export`/`local`/`readonly VAR=字面量` 算已知字面量。`declare`/`typeset` 一律、另外三个带任何选项时，所设或加属性的变量在本行其余部分都不可信（`declare -i W` 之后 `W=1+1` 是 2）；`(( … ))` 与 `let` 里出现 `++`、`--` 或任何赋值运算符（`=`、`+=`、`<<=` 等，不含 `==`、`<=`、`>=`、`!=`）时，被赋值的变量不可信；表达式里带 `$`、`[` 或反引号时全部变量不可信。`if ((…))`、`while ((…))` 同样。以下情况变量的值也不可信，读到它的拆除判不出，拦截文案会点名是哪个变量、为什么：在 `&&` 之后赋值（只在那条链内可信）；在 `||`、管道、后台命令里赋值；在 if/while/case/花括号里赋值；值含变量、命令替换或转义；前缀赋值；`+=` 追加；`eval/read/source/unset/mapfile/let/printf -v` 在本 shell 跑过之后（在管道里子 shell 跑的段、后台命令里跑的不算，§3.5 表一）；子 shell 里赋值；行里根本没赋值。

### 3.3 字面量 for 循环（D5）

`for w in a b c; do …; done` 的词表全是裸字面量（不含 `$`、反引号、通配、花括号、波浪号、引号）且不超过 32 个时，循环体按每个值各读一遍，等同于把 n 条命令手写出来。词表不满足这两条、或展开后超过 512 段时不展开，循环变量在循环体内外都判不出。

**循环体内**对循环变量的使用总是按每个值展开，不论循环前面是 `&&`、`||`、`|`，还是在 if/while/case、花括号、函数体或子 shell 里：循环没执行，循环体也不会执行，所以展开永远安全。循环体里变量按本行规则读，目录按复合结构规则读（体内的 `cd` 让目录变成未知）。体内出现能给变量赋值的内建（`read`、`mapfile/readarray`、`printf -v`、`let`、`eval`、`source/.`、`unset`、`declare/typeset/local/export/readonly`）时，它可能赋值的变量从那里起遗忘，体内其后与循环之后都判不出；体内给循环变量直接赋字面量（`w=c`）照 shell 语义读。循环体里只要有 `break`、`continue`（或 return/exit），体内赋值的变量在整个循环里都判不出（某一轮可能在赋值之前就跳到下一轮）。C 风格 `for (( … ))` 不展开，循环头里赋值的变量（`i=0`、`i++`）从循环头起判不出。

**循环之后**对循环变量（以及循环体里赋过的变量）的使用：只有循环在与这次使用同一层级上一定执行且每一轮都跑完时，才取最后一个值，即循环开头不在 `&&`、`||`、`|` 之后（含运算符后换行的写法），不在管道或后台里，不在 if/while/case、花括号、函数体里，循环体也没有 `break/continue/return/exit`；否则从循环之后起判不出。子 shell 里的循环照子 shell 规则：同一个子 shell 里其后的使用取最后一个值，出了 `)` 恢复进子 shell 之前的值。

这一遍与 S5 共用，S5 读提交所在目录时同样适用；循环体里的 `git checkout/switch` 对 S5 仍算切分支。

### 3.4 worktree 容器

`rm` 的操作数落在 `.claude/worktrees/` 或 `.worktrees/` 里，就是在删 worktree：运行期操作数判不出，拦；容器本身展开成其中每个 worktree；通配展开；上级目录里有容器的，展开其中每个 worktree。

「整行提到 worktree 目录、`rm` 的目标又读不出」这条启发式只认 `.claude/worktrees`。按 21 天的真实命令实测，把 `.worktrees` 并进这条会新增 11 次拦截，全是临时目录，没有一次命中（D8：这条启发式不收窄也不放宽）。

执行器在运行时交给 rm 的参数，一律算运行期参数（`fed_at_runtime`、`_fed_container`，任务 a13520b9 第二至四轮审查）：xargs 只有一种写法不算：恰好一个 `-I R`（含连写 `-IR`），其余选项都在白名单里（`-0`/`--null`、`-r`/`--no-run-if-empty`、`-t`/`--verbose`、`-P N`/`--max-procs`、`-d D`/`--delimiter`，`_XARGS_NEUTRAL`），rm 的参数里又没有 R；其余一律算（不带 `-I` 时读到的值追加在后面；`-J`、`-i`、`-n`、`-L`、`-l`、`-E`、`-e` 与认不出的选项会让值换个地方放：BSD 的 `-J @` 没有单独的 `@` 时照样追加，GNU 的 `-I@ -n2` 恢复追加、`-I@ -i` 改用 `{}`，第五轮审查）。xargs 的取值选项按 GNU 与 BSD 两份手册核对：`-I`、`-J`、`-R`、`-S`、`-L`、`-n`、`-P`、`-s`、`-E`、`-d`、`-a` 带下一个词作值，`-e`、`-i`、`-l`、`--eof`、`--replace`、`--max-lines` 的值只能连写，`-e`、`-i`、`-l` 在短选项簇里也结束这一簇（`-eJ` 的 J 是 `-e` 的值，不是 BSD 的 `-J`，第六轮审查）；`find … -exec`、`-execdir` 的 rm 参数里出现了 `{}` 才算（`find .worktrees -maxdepth 1 -exec rm -rf /tmp/x \;` 什么也没交给 rm，照普通 rm 读）。算的时候，不管 rm 的固定参数读不读得出，它的目标都要到运行时才知道全，一律看喂它的那一段：xargs 看同一条管道里排在它前面的命令，find 看它在 rm 之前的词（搜索起点与 `-path`、`-name` 一类条件），其中的变量按本行给它赋的值读（一行只读一次，各执行器共用；每个变量名只查一次，不论引用多少次）。这一段按操作数的同一条规则（`_container_in`）把 `.claude/worktrees` 或 `.worktrees` 写成路径的一段，就按判不出拦：`printf '%s\n' .worktrees/x | xargs rm -rf`、`find .worktrees -print0 | xargs -0 rm -rf -- /tmp/build`、`find .worktrees -print0 | xargs -0 -I@ rm -rf @`、`find .worktrees -name x -exec rm -rf {} +`、`W=$PWD/.worktrees; ls -d "$W"/* | xargs rm -rf`。行里只是提到 `.worktrees`、喂 rm 的却是别处的（`cd .worktrees/x && printf build | xargs rm -rf`、`ls .worktrees; rm -rf "$T"`）照旧放行。这类 rm 的目标既然读不全，上一段的整行启发式（只认 `.claude/worktrees`）对它同样适用。本机会话记录 95,141 条不同的 Bash 命令（按命令文本去重，同一命令在不同目录下执行只留第一次的目录）按 §8 的办法回放（只比由命令行本身决定的拦截，另比交给评估的目标）：底座与本版都拦 25 行，逐行相同、理由相同，交给评估的目标逐行相同；S4 读的行 5154 → 5153，少的一行是 `rm -f -- $MT/…`（`--` 之后的运行期值不会是 `-r`）（2026-12-07）。

### 3.5 执行位置：操作符语义、效果表与默认结论（封闭）

git 命令在哪里执行，S4 与 S5 只读一个结论（`_place_of`），各自施加策略。这个结论靠构造封闭，不靠逐个列举写法：

- 词法只有一遍（`_line_parts`，线性、不看期限；heredoc、拆词与展开见表四）。预扫（`reads`）只看这一行与它交出去的每一行脚本里跑的命令（`runs_of`：命令词，以及表三里的执行器交出去的命令；脚本渠道见表三下的清单），引号里的参数、别的命令的参数都不是命令。期限用完时，判断这一行归哪个守卫，读的也是这一遍。S3 读 `git add` 也走它。
- 执行位置只按下面的操作符语义推进（`_Walk._join` 是唯一读操作符的地方；`_Walk._move`、建出的东西、赋值可信与否、循环之后的值都只读它的结论），只有效果表里的命令会改变位置或建出东西，而且只在失败会传播时才算数。执行器交出去的命令按执行器表找，交出去的一行脚本从执行器所在的位置接着走（`_Walk._hand_over`）。
- 读法是整趟读的参数（`_readings`）：一行按 bash 读法、zsh 读法各走一遍，各自得出有序的命令序列（位置、切分支、提交的先后都在各自的序列里），S4 与 S5 的策略分别作用在每一遍上，最终取更严的（下文「两种读法」）。
- 其余一律落到默认结论。

**表一 操作符语义**（唯一定义处：`_Walk._join`）

| 操作符 | 后一条何时执行 | 前面的效果对后一条是否确定 |
|---|---|---|
| `&&` | 前一条成功之后 | 确定：同一条 `&&` 链里，前面建出的东西都在，前面的 cd 都成功了 |
| `\|\|` | 前一条失败之后 | 不确定：链上的效果与位置都不再算数 |
| `;`、换行、`&` 之后 | 总是 | 不确定；只有评估时就成立的事实（cd 的目标现在就在）算数 |
| `\|` | 同时 | 管道前段在自己的子 shell 里；最后一段，bash 读法在子 shell 里，zsh 读法在本 shell 里。子 shell 里的位置变化与效果出不来；前段的失败不传播，整条管道的状态与建出的东西是最后一段的；zsh 读法里最后一段换了位置，之后位置不确定 |
| `&` 之前 | 在后台的子 shell 里 | bash 读法：`&` 结束的整条与或链（`a && b &` 的 a 与 b）在后台；zsh 读法：只有其中最后一条管道（b）在后台，前面的（a）在本 shell 照 `&&`、`\|\|` 执行。后台里的位置变化与效果出不来，后一条不等它 |
| `( … )` | 子 shell | 里面的位置变化与效果出不来 |
| `if`、`while`、`for`、`case`、`{ }` 里 | 可能不执行 | 里面的 cd 让位置不确定（字面量 for 循环按 §3.3 展开） |

一条 cd 之后，位置在链外也确定，要两条同时成立：这条 cd 一定执行（它是链头，或前面都是一定成功的命令：一定成功的 cd、赋值、`true`、`:`），目标现在就在。否则只对它所在的 `&&` 链余下的命令成立，链一断就不确定。相对路径的 cd 从不确定的位置出发仍不确定，绝对路径的 cd 从头算；`$PWD` 取当前推进到的位置，位置不确定时不展开。

「出不来」只有一种做法：每层嵌套各记下当前与或链、当前管道、当前管道段开头时的状态（位置、变量、`&&` 链上建出的东西），`|` 或 `&` 结束一段在子 shell 里跑的代码时回到那份状态；那段代码赋过的变量回来后不可信（§3.2），建出的东西只在它的状态传到链上（管道最后一段）时算数。那段代码里会在看不见处改变量的命令（eval、read、source 等，§3.2）改不了本 shell 的变量，回来后变量照旧；只有它在本 shell 跑时（zsh 读法的管道最后一段）才让变量不可信（维护者 2026-11-30 裁定：管道里的 eval 照本表读）。子 shell `( … )` 回到进去时的状态，里面赋的变量恢复成进去前的值。zsh（以及 ksh）其实把管道最后一段放在本 shell 跑，`true | cd X` 之后确实在 X；这里按不确定读，与上一版的结论相同，不因区分读法而放宽。

**表二 效果表**（唯一定义处：`_cd_destination`、`_made_by`、`_CHECKOUT_ROOT_MAKERS`；git 自己的选项与前缀赋值在 `_git_invocations`，读 `_GIT_VALUED_OPTIONS` 与 `Run.assigns`；赋成 shell 变量的那一行在 `_Walk._git_env`；两者经 `_git_place` 合成一个结论）

| 命令 | 效果 |
|---|---|
| `cd`（含 `command cd`、`builtin cd`、`time cd`） | 移到目标：裸 cd、`cd --` 去 `$HOME`；字面量与值已知的变量照写法；`cd -`、值未知的变量、命令替换、`~user` 让位置不确定；操作数不止一个（`cd a b`，或拆词拆出了几个）时 bash 报错不动、zsh 做字符串替换，位置不确定 |
| `env cd`、`nohup cd`、`exec cd`、`sudo cd` | 跑的是外部程序，shell 不动 |
| `pushd`、`popd` | 位置不确定 |
| `mkdir <目录>…` | 建出每个目录；带 `-p` 时它上面现在不在的各级也一并建出 |
| `mv`、`cp`、`ln … <目标>` | 建出目标；目标是已有目录时，建出的是其中每个来源同名的条目 |
| `git init [<目录>]`、`git clone <url> [<目录>]`、`git worktree add <路径>` | 建出一个 checkout 根（目录缺省时：`init` 是当前位置，`clone` 取 url 的末段名），连同它上面现在不在的各级 |
| `env -C <目录>`、`sudo -D <目录>`、`parallel --wd <目录>` | 这一条命令在那个目录执行；相对路径从当前位置算 |
| git 自己的全局选项（git 与子命令之间）与作用到这条 git 的前缀赋值：写在这条 git 上的（`GIT_DIR=… git`、`env GIT_DIR=… git`），以及交出这条 git 的命令上的（`GIT_DIR=… bash -c 'git …'`、`env GIT_DIR=… sh -c …`、`GIT_DIR=… find … -exec …`：子进程继承环境，一层层往下都算；命令替换继承它所在的 shell 的环境，不继承这条命令的前缀） | `-C <目录>`：这条 git 在那个目录执行，相对路径从当前位置算，几个依次算（`-C ""` 不动）。`--git-dir <目录>`、`--git-dir=<目录>`、前缀 `GIT_DIR`：仓库就是它，相对路径在全部 `-C` 之后算；名为 `.git` 时这条 git 落在它的上级（那个 checkout 的 HEAD 与引用），否则（裸仓库、链接 worktree 的 git 目录、别的名字）判不出。`--work-tree`、`--work-tree=`、前缀 `GIT_WORK_TREE`：只换工作区，仓库与 HEAD 仍从位置去找，位置不动。前缀 `GIT_COMMON_DIR`：判不出。其余带值的选项（`-c`、`--namespace`、`--config-env`、`--attr-source`、`--super-prefix`）连同值跳过，位置不动 |
| 本行把 `GIT_DIR`、`GIT_COMMON_DIR` 赋成 shell 变量（`export GIT_DIR=…` 或单独一条赋值；交给 eval 的前缀赋值（`GIT_DIR=… eval …`）也是：eval 的脚本里它是本 shell 的变量，bash 导出给 eval 跑的命令，zsh、ksh、dash 不导出，2026-11-30 实测） | 它导没导出判不出：之后本 shell 与它交出去的脚本里的 git，仓库判不出 |

git 的选项要定位置，是因为 S4 与 S5 关心的都是仓库，不是工作区（git 2.39 实测）：S4 删的引用、列的 worktree、`-d` 要看的 HEAD 都在仓库里，`worktree remove` 的相对路径按 git 运行的目录解析；S5 核对的是提交落在哪条分支，也就是仓库的 HEAD，认领挂在那个 checkout 的根上。`--work-tree` 只决定提交取哪个目录的文件：`git --work-tree=X branch -D b` 删的是当前目录所在仓库的 b，`git --work-tree=X commit` 落在当前目录所在仓库的 HEAD。`--git-dir=X/.git` 从别处提交，落在 X 的 HEAD 分支上。

**表三 执行器表**（唯一定义处：`_EXECUTORS`；只有 `runs_of` 读它）

执行器是把参数里的一条命令交出去跑的命令。表里的执行器，交出去的命令用同一个词法器（`_line_parts`）读，交出去的若又是执行器，照样往下读；表外命令的参数一律是数据。

| 执行器 | 交出去的命令 | 选项 | 在本 shell 跑 |
|---|---|---|---|
| `command`、`builtin`、`time` | 选项之后的词；`command -v`、`-V` 只查名字，什么也不跑 | `time -o`、`-f` 带值 | 是 |
| `exec`、`nohup`、`chronic`、`unbuffer`、`coproc` | 选项之后的词（`coproc` 的在它自己的子 shell 里跑：`coproc (( N=42 ))` 读成那个子 shell 的括号，赋值出不来） | `exec -a` 带值 | 否 |
| `env`、`sudo` | 选项与 `VAR=值` 之后的词 | 各自带值的选项；`env -C`、`--chdir`、`sudo -D`、`--chdir` 改目录 | 否 |
| `doas`、`nice`、`ionice`、`stdbuf`、`caffeinate`、`xargs` | 选项之后的词 | 各自带值的选项 | 否 |
| `timeout`、`flock` | 选项与一个前置操作数（时长、锁文件）之后的词 | 各自带值的选项 | 否 |
| `watch` | 选项之后的词拼成一行脚本（`watch` 交给 `sh -c` 的就是它） | `-n` 等带值 | 否 |
| `parallel` | `:::`、`::::` 之前的词拼成一行脚本；没有命令时，`:::` 之后每个参数各是一行，命令来自文件或标准输入时不在这一行上，parallel 当外部程序（渠道清单） | `-j` 等带值；`--wd` 改目录 | 否 |
| `find` | 每个 `-exec`、`-execdir`、`-ok`、`-okdir` 到 `;`（或紧跟 `{}` 的 `+`）为止；`-execdir`、`-okdir` 的目录是找到的那一项，判不出 | | 否 |
| `sh`、`bash`、`zsh`、`dash`、`ksh` | `-c`（可合写，如 `-lc`）之后的第一个操作数是一行脚本；没有 `-c` 也没有操作数（或带 `-s`）时读标准输入（下面的渠道清单）；有操作数就是脚本文件，参数是数据；`-n` 只查语法，`--version`、`--help` 只打印，什么也不跑。脚本按这个 shell 的读法读（下文「两种读法」） | `-o`、`+o`、`-O`、`+O`、`--rcfile`、`--init-file` 带值 | 否 |
| `eval` | 其后的词拼成一行脚本 | | 是 |
| `trap` | 第一个操作数是一行脚本（`-`、空串只是重置或忽略信号），收到信号或退出时才跑：那时的位置与变量都判不出 | | 否 |

- 命令词前的保留字与 `VAR=值` 在每一层都跳过（`time IFS= read`、`env A=1 git`）。执行器写成路径（`/usr/bin/time`）时是外部程序，不在本 shell 跑。
- 在本 shell 跑的才改变位置：`command`、`builtin`、`time` 后面的 cd 照表二读；eval 的脚本里位置有变（cd、复合结构里的 cd），eval 之后位置不确定。别的执行器在子进程里跑，里面的 cd 出不来（表二的 `env cd`、`sudo cd` 即此）。
- 交出去的一行脚本从执行器所在的位置读起，同一条 `&&` 链里此前建出的东西照算；子进程里的脚本不认外层 shell 的变量，eval 的脚本认。前缀赋值随交出去的命令走，见表二 git 一行与其下一行。
- 交出去的脚本最多读 3 层（`_NESTING_LIMIT`），命令替换另计、最多读 8 层（`_SUBSTITUTION_LIMIT`：它写在本行自己的文本里，多一层只多扫一遍那段文本；21 天真实命令最深 4 层，`$(basename $(dirname $(dirname $(dirname $d))))`），一条命令最多经过 16 个执行器（`_CHAIN_LIMIT`，`sudo sudo …`、`find -exec find -exec …`），都同受 §4.0 的总期限约束。超过的那一层当外部程序（渠道清单最后一行）：嵌套超限的脚本不读，第 17 个执行器是一条普通命令，参数是数据。
- 表外命令的参数是数据（`ssh host git …`、`grep "rm -rf" .`）；命令词本身是运行期值时（`$G branch -D x`）同样不知道它跑什么，参数也当数据；交给 shell 但看不见内容的脚本（渠道清单最后一行）同理。这三条是有意的放宽，回放证据见 §7.2。

**交出去的脚本渠道**（封闭清单；唯一定义处：执行器在 `runs_of`，标准输入在 `_drop_redirections`，替换在 `substitutions`，每一行交出去的脚本经 `_script`，嵌套上限在 `levels_into`）：一行里要跑的命令，除了命令词，只从下面这些渠道来，都用同一个词法器读，嵌套上限与总期限照旧。

| 渠道 | 读成 |
|---|---|
| `sh -c` 等的 `-c` 操作数；eval、watch、parallel 拼成的一行；trap 的第一个操作数 | 一行脚本，从执行器所在的位置读起（表三） |
| shell 执行器（表三）读标准输入 | 描述符 0 上只有一个输入重定向，而且是 here-string 或 heredoc（表四）时，它就是脚本；标准输入来自管道（`cat x.sh \| bash`）、文件（`bash <x.sh`）、`<&`、`<>`、别的描述符上的 heredoc（`bash 3<<EOF` 的正文给的是描述符 3）、几个输入重定向（zsh 会把它们接起来读），或者什么都没给，脚本都不在这一行上（下一行） |
| `$( … )`、反引号、`<( … )`、`>( … )` | 子 shell 里的一行脚本，在这条命令之前执行：从这条命令所在的位置读起，认本行此刻的变量，里面的位置变化与赋值出不来。单引号里的不算；双引号里只认 `$( … )` 与反引号；不加引号的 heredoc 正文里的 `$( … )` 与反引号由本行执行，照算，加引号的是数据；`$(( … ))` 是算术，其中的 `$( … )` 照算。拆除与提交在里面照常判定 |
| 看不见内容：按表四展开后仍是运行期值的部分（X 本行不知道时的 `bash -c "$X"`、`eval "$X"`，`eval "$(ssh-agent -s)"`）、上一行里不在这一行上的标准输入、parallel 来自文件或标准输入的命令、交出去的脚本嵌套超过 3 层、命令替换嵌套超过 8 层、执行器链超过 16 个 | 当外部程序，与 `./cleanup.sh`、`bash cleanup.sh`、命令词是运行期值（表三下）同一条规则：只读命令行上看得见的部分。「看得见」以表四展开后的结果为准：值本行知道的变量（同一行字面量赋值的 `CMD`）经 `bash -c "$CMD"`、`eval "$CMD"`、描述符 0 上的 here-string 交出去，展开后就是看得见的脚本，照读；展开后仍是运行期值的部分，读成一行时就是值未知的命令词，参数是数据（表三下），这条命令不改变位置、不建出东西；没有文本的（管道、文件、parallel 的标准输入）什么也不读。预扫不展开：交出去的脚本里值未知的命令词照「命令词是运行期值」算可能（`guards_due`），带拆除词或 commit 的行交给 S4、S5，由 walk 展开后判定；没有这些词的行照旧不读。看得见的部分照读：`eval "$(cmd)"` 里的 cmd 走上一行的命令替换，eval 本身仍按 §3.2 让变量不可信。代价：藏在这类脚本里的拆除与提交不受保护，和藏在 cleanup.sh 里的一样（维护者 2026-11-30 裁定，§7.2） |

**表四 词法：展开、拆词与 heredoc**（唯一定义处：展开与拆词在 `_split_words`，heredoc 在 `_rewrite_heredocs`；预扫、walk、交出去的脚本都经它们）

| 写法 | 读成 |
|---|---|
| `"$W"`、`"${W}"`（双引号里，值已知） | 值原样一个词，不拆，不通配 |
| `$W`（不带引号，值已知），bash、sh、dash、ksh 的读法 | 按 IFS 拆成多个词。IFS 本行没赋过值（或只作前缀赋值）时是空格、制表、换行：连着的空白算一处分隔，开头结尾的空白不产生空词；本行给 IFS 赋了字面量就按那个值拆，其中的非空白字符每个算一处分隔。IFS 的值判不出，或值里有通配符（`*`、`?`、`[`，展开要看磁盘）时，这个展开要到运行时才有 |
| `$W`（不带引号，值已知），zsh 的读法 | 不拆也不通配（zsh 的默认选项），整个值是一个词 |
| `$W`（不带引号，值为空；bash 读法里还有只含 IFS 空白的值） | 两种读法都不产生词：`git $O commit`（O 为空）就是 `git commit`，`$P git commit` 就是 `git commit`；带引号的 `"$W"` 仍是一个空词 |
| 赋值形态的词 `NAME=$W`：在命令名之前，或作 `export`、`local`、`readonly`、`declare`、`typeset` 的参数 | 不拆，不通配（两种读法相同） |
| `$X`（值未知） | 运行期值：在命令词位置时参数当数据（表三下的放宽），在参数位置时那个参数判不出 |
| `<<'EOF'`、`<<"EOF"` | 正文原样，是这条命令的标准输入 |
| `<<EOF`、`<<-EOF` | 正文按双引号里的规则展开（`"` 照写，不是引号）后是标准输入；`<<-` 去掉正文各行与结束行开头的制表符 |
| 正文到哪里为止 | 到只有结束符的那一行（结束符前可以有空白，或紧跟一个 `)`：bash 在 `$( … )` 里这样结束）；`EOFX`、`EOF is …` 都是正文。一行有几个 heredoc 时依次取其后的行作各自的正文；运算符所在那一行余下的部分照常是命令；没有结束行的 heredoc 照原样读 |

- heredoc 交给 shell（表三的 sh、bash、zsh、dash、ksh 没有 `-c` 也没有脚本文件时读标准输入，heredoc 在描述符 0 上）就是交给它的一行脚本，照表三递归读，嵌套上限与总期限照旧；交给别的命令（`cat`、`python3 -`、`git commit -F -`、带脚本文件的 `bash x.sh`）是数据。经管道交给 shell（`cat <<EOF | bash`）仍是从管道读，脚本不在这一行上，bash 当外部程序，正文是给 cat 的数据（渠道清单）。

**两种读法**（唯一定义处：`_readings` 与 `Dialect`；读法相关的判断只在 `_split_words`（拆词）与 `_Walk._join`（`&`、管道末段））

- 守卫不知道这一行由哪个 shell 跑：Claude Code 用用户的登录 shell（macOS 默认 zsh），Codex 与 Linux 上常是 bash。21 天回放里 S5 因拆词多看到提交的 20 行（`G="git -c …"; $G commit`，或值里就带 commit 的 `$C -m …`），按会话记录对上结果：17 行在 zsh 里以 `command not found` 退出 127，提交没有发生；3 行写的是 `eval $G commit`，eval 把拼起来的词再读一遍，zsh 里也拆开，提交真的发生了，旧版没有看到。zsh 读法里 `$G commit`（G 含空格）是名为 `git -C …` 的命令，什么也不跑；bash 读法里它就是一次提交。
- 所以读法是整趟读的参数，不是对命令去重：一行按 bash 读法、zsh 读法各走一遍，for 循环的展开、eval、交出去的脚本、命令替换都在各自那一遍里读，各自得出有序的命令序列。S4 在每一遍上各自规划（切分支等 HEAD 变化按那一遍的先后算），两遍的拆除目标一起评估；S5 在每一遍上各自按先后判切分支与提交，两遍的提交都核对。结论取更严的：S4 判不出 > 评估 > 放行；S5 判不出 > 提交前切了分支 > 认领 > 探测 > 放行。
- 两种读法只在三处不同：不带引号的已知值是否拆词（表四）、`&` 让整条与或链还是最后一条管道进后台、管道最后一段在不在本 shell（表一）。第一遍里没有一处遇到读法不同（读出的词相同，`&` 前的与或链只有一条管道或前面的管道没改变任何状态，管道最后一段没换位置），第二遍必然相同，只走一遍；这只是省一遍，不改结论。
- 交出去的脚本按接手的 shell 读：`bash -c`、`sh -c`、`dash -c`、`watch`（交给 `sh -c`）按 bash 读法，`zsh -c` 按 zsh 读法，`ksh -c` 拆词与 `&` 同 bash、管道最后一段同 zsh（ksh 93 实测）；eval、trap、parallel 与命令替换的脚本随当前这一遍的读法。

**默认结论**：位置不确定，S4 判不出、拦；S5 硬拦「目标仓库判不出」。效果表之外的命令不改变位置，也不建出任何可依赖的东西；效果只在失败会传播时算数（同一条 `&&` 链里，不在管道前段，不在后台）。位置确定之后：现在就在的目录照现状判定（本行又新建过它的，S4 判不出、S5 照现状）；现在不在、但同一条 `&&` 链里建出的目录，S4 判不出，S5 按最近的已存在上级目录所在的 checkout 根判认领，建在同链新建的 checkout 根里的，没有认领、放行。

**用例样本**：下面七张表的每一行，S4、S5 各生成一条用例（`tests/unit/hooks/test_teardown_guard.py` 的 `TestPlaceTable`、`TestReadingTable`），改规则先改上面四张表、渠道清单与默认结论，再对样本。对照复核以上面四张表与默认结论为准，样本只是它们的实例。执行器表里的每个执行器，在执行器样本里至少有一行把拆除藏在它交出去的命令里（S4 不放行），一行只带普通参数（S4 放行），由 `TestExecutorTable` 对着 `_EXECUTORS` 核对。

布景：会话目录 `{repo}` 是一个仓库（目录名 `main`），分支 topic 上有只此一份的 commit，master 被别的会话认领；`sub` 是其中已有的子目录（`sub x` 不存在）；`{plain}` 是仓库外已有的普通目录，也是 `$HOME`；`missing` 不存在；`fresh` 不存在。`ARGS` 在 S4 换成 `branch -D topic`，在 S5 换成 `commit -m x`；`⏎` 是换行，`⇥` 是制表符，`‵` 是反引号，`\|` 是竖线。

S4 的结论：`评估`＝在那个位置照常评估（本布景里拦「只能从这条引用到达」）；`判不出`＝拦，执行位置或要执行的命令判不出；`放行`＝不拦（那里不是仓库，没有可丢的；或者行里没有拆除）。S5 的结论：`认领`＝按那个 checkout 根的认领判（本布景里被别的会话认领，拦）；`判不出`＝硬拦「目标仓库判不出」；`新根`＝落在同链新建的 checkout 根上，放行；`探测`＝那里不是仓库，git 探测失败，只提示；`切换`＝提交之前切了分支，拦；`放行`＝行里没有提交，不拦、无提示。

操作符语义的样本：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| O01 | 不换目录 | `git ARGS` | 评估 | 认领 |
| O02 | `&&`，目标在 | `cd sub && git ARGS` | 评估 | 认领 |
| O03 | `;`，目标在 | `cd sub; git ARGS` | 评估 | 认领 |
| O04 | 换行，目标在 | `cd sub⏎git ARGS` | 评估 | 认领 |
| O05 | `&&`，目标不在 | `cd missing && git ARGS` | 判不出 | 判不出 |
| O06 | `;`，目标不在 | `cd missing; git ARGS` | 判不出 | 判不出 |
| O07 | 换行，目标不在 | `cd missing⏎git ARGS` | 判不出 | 判不出 |
| O08 | `\|\|` 之后的 cd | `true \|\| cd sub; git ARGS` | 判不出 | 判不出 |
| O09 | 可能不执行的 cd，链断之后 | `false && cd sub; git ARGS` | 判不出 | 判不出 |
| O10 | 一定成功的链，链断之后 | `cd sub && true; git ARGS` | 评估 | 认领 |
| O11 | 管道前段的 cd | `cd {plain} \| cat; git ARGS` | 评估 | 认领 |
| O12 | 管道末段的 cd | `true \| cd {plain}; git ARGS` | 判不出 | 判不出 |
| O13 | 后台的 cd | `cd {plain} & git ARGS` | 评估 | 认领 |
| O14 | 子 shell 里的 cd | `(cd {plain}); git ARGS` | 评估 | 认领 |
| O15 | 复合结构里的 cd | `if true; then cd sub; fi; git ARGS` | 判不出 | 判不出 |
| O16 | 失败的 cd 之后接相对 cd | `cd missing; cd ..; git ARGS` | 判不出 | 判不出 |
| O17 | 失败的 cd 之后接绝对 cd | `cd missing; cd {repo}; git ARGS` | 评估 | 认领 |
| O18 | `$PWD` 跟着位置 | `cd sub && git -C "$PWD" ARGS` | 评估 | 认领 |

效果表的样本：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| E01 | 裸 cd | `cd && git ARGS` | 放行 | 探测 |
| E02 | `cd --` | `cd -- && git ARGS` | 放行 | 探测 |
| E03 | 字面量绝对路径 | `cd {plain} && git ARGS` | 放行 | 探测 |
| E04 | 已知值，相对 | `W=sub; cd "$W" && git ARGS` | 评估 | 认领 |
| E05 | 已知值，绝对 | `W={plain}; cd "$W"; git ARGS` | 放行 | 探测 |
| E06 | 字面量 for 循环之后的值 | `for W in x sub; do :; done; cd "$W" && git ARGS` | 评估 | 认领 |
| E07 | `command cd` | `command cd {plain} && git ARGS` | 放行 | 探测 |
| E08 | `builtin cd` | `builtin cd {plain} && git ARGS` | 放行 | 探测 |
| E09 | `env cd` | `env cd {plain}; git ARGS` | 评估 | 认领 |
| E10 | `nohup cd` | `nohup cd {plain}; git ARGS` | 评估 | 认领 |
| E11 | `command -v cd` | `command -v cd; git ARGS` | 评估 | 认领 |
| E12 | `pushd` | `pushd sub; git ARGS` | 判不出 | 判不出 |
| E13 | `cd -` | `cd -; git ARGS` | 判不出 | 判不出 |
| E14 | 值未知的变量 | `cd "$X" && git ARGS` | 判不出 | 判不出 |
| E15 | `~user` | `cd ~nobody; git ARGS` | 判不出 | 判不出 |
| E16 | mkdir | `mkdir fresh && cd fresh && git ARGS` | 判不出 | 认领 |
| E17 | `mkdir -p` 建出各级 | `mkdir -p fresh/sub && cd fresh && git ARGS` | 判不出 | 认领 |
| E18 | 不带 `-p` 只建末级 | `mkdir fresh/sub && cd fresh && git ARGS` | 判不出 | 判不出 |
| E19 | 已有的目录再建一次 | `mkdir -p sub && cd sub && git ARGS` | 判不出 | 认领 |
| E20 | `git init` 当前位置 | `mkdir fresh && cd fresh && git init -q && git ARGS` | 判不出 | 新根 |
| E21 | `git init` 目标 | `git init -q fresh && cd fresh && git ARGS` | 判不出 | 新根 |
| E22 | `git init` 带取值选项 | `git init -q -b trunk fresh && cd fresh && git ARGS` | 判不出 | 新根 |
| E23 | `git clone` 目标 | `git clone -q {repo} fresh && cd fresh && git ARGS` | 判不出 | 新根 |
| E24 | `git clone` 取 url 名 | `cd {plain} && git clone -q {repo} && cd main && git ARGS` | 判不出 | 新根 |
| E25 | `git worktree add` 目标 | `git worktree add -q fresh -b wtb && cd fresh && git ARGS` | 判不出 | 新根 |
| E26 | `-C` 已有 | `git -C sub ARGS` | 评估 | 认领 |
| E27 | `-C` 不是仓库 | `git -C {plain} ARGS` | 放行 | 探测 |
| E28 | `-C` 值未知 | `git -C "$X" ARGS` | 判不出 | 判不出 |
| E29 | `-C` 不在 | `git -C missing ARGS` | 判不出 | 判不出 |
| E30 | `-C` 链内新建 | `mkdir fresh && git -C fresh ARGS` | 判不出 | 认领 |
| E31 | `-C` 链内新根 | `git init -q fresh && git -C fresh ARGS` | 判不出 | 新根 |
| E32 | `env -C` | `env -C sub git ARGS` | 评估 | 认领 |
| E33 | 绝对 `-C` 不受失败的 cd 影响 | `cd missing; git -C {repo} ARGS` | 评估 | 认领 |
| E34 | cd 的操作数不止一个 | `cd sub x; git ARGS` | 判不出 | 判不出 |

默认结论的样本（表外写法，不靠新增规则，落在默认结论上）：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| D01 | 效果跨 `;` 不算 | `mkdir fresh; cd fresh; git ARGS` | 判不出 | 判不出 |
| D02 | 效果跨换行不算 | `mkdir fresh && cd fresh⏎git ARGS` | 判不出 | 判不出 |
| D03 | 管道前段的建根不算 | `git init -q fresh \| tee /dev/null && cd fresh && git ARGS` | 判不出 | 判不出 |
| D04 | 后台的建根不算 | `git init -q fresh & cd fresh && git ARGS` | 判不出 | 判不出 |
| D05 | 别的链建的根不算 | `git init -q fresh; cd fresh && git ARGS` | 判不出 | 判不出 |
| D06 | `-C` 指向跨 `;` 新建的目录 | `mkdir fresh; git -C fresh ARGS` | 判不出 | 判不出 |
| D07 | `-C` 指向跨 `;` 建的根 | `git init -q fresh; git -C fresh ARGS` | 判不出 | 判不出 |
| D08 | 位置不确定时 `$PWD` 不展开 | `cd missing; cd ..; git -C "$PWD" ARGS` | 判不出 | 判不出 |
| D09 | 表外命令建出的目录 | `tar -xf x.tar && cd fresh && git ARGS` | 判不出 | 判不出 |
| D10 | 子进程里的 cd | `sudo cd {plain}; git ARGS` | 评估 | 认领 |

执行器的样本（`形态` 以执行器名开头的行由 `TestExecutorTable` 核对覆盖）：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| X01 | `command` 交出命令 | `command git ARGS` | 评估 | 认领 |
| X02 | `command -v` 只查名字 | `command -v git ARGS` | 放行 | 放行 |
| X03 | `builtin` 交给 eval | `builtin eval "git ARGS"` | 评估 | 认领 |
| X04 | `builtin` 普通参数 | `builtin echo ARGS` | 放行 | 放行 |
| X05 | `time` | `time git ARGS` | 评估 | 认领 |
| X06 | `time` 普通参数 | `time -p echo ARGS` | 放行 | 放行 |
| X07 | `exec` 带值选项 | `exec -a g git ARGS` | 评估 | 认领 |
| X08 | `exec` 普通参数 | `exec echo ARGS` | 放行 | 放行 |
| X09 | `nohup` | `nohup git ARGS` | 评估 | 认领 |
| X10 | `nohup` 普通参数 | `nohup echo ARGS` | 放行 | 放行 |
| X11 | `env` 选项与赋值 | `env -u X A=1 git ARGS` | 评估 | 认领 |
| X12 | `env -C` 目录不在 | `env -C missing git ARGS` | 判不出 | 判不出 |
| X13 | `env` 普通参数 | `env A=1 echo ARGS` | 放行 | 放行 |
| X14 | `sudo` 带值选项 | `sudo -u root git ARGS` | 评估 | 认领 |
| X15 | `sudo -D` 换目录 | `sudo -D {plain} git ARGS` | 放行 | 探测 |
| X16 | `sudo` 普通参数 | `sudo -u root echo ARGS` | 放行 | 放行 |
| X17 | `doas` | `doas -u root git ARGS` | 评估 | 认领 |
| X18 | `doas` 普通参数 | `doas echo ARGS` | 放行 | 放行 |
| X19 | `nice` | `nice -n 5 git ARGS` | 评估 | 认领 |
| X20 | `nice` 普通参数 | `nice -n 5 echo ARGS` | 放行 | 放行 |
| X21 | `ionice` | `ionice -c 3 git ARGS` | 评估 | 认领 |
| X22 | `ionice` 普通参数 | `ionice -c 3 echo ARGS` | 放行 | 放行 |
| X23 | `timeout` 前置时长 | `timeout -s KILL 5 git ARGS` | 评估 | 认领 |
| X24 | `timeout` 普通参数 | `timeout 5 echo ARGS` | 放行 | 放行 |
| X25 | `flock` 前置锁文件 | `flock /tmp/x.lock git ARGS` | 评估 | 认领 |
| X26 | `flock` 普通参数 | `flock /tmp/x.lock echo ARGS` | 放行 | 放行 |
| X27 | `stdbuf` 带值选项 | `stdbuf -o L git ARGS` | 评估 | 认领 |
| X28 | `stdbuf` 普通参数 | `stdbuf -oL echo ARGS` | 放行 | 放行 |
| X29 | `caffeinate` | `caffeinate -t 5 git ARGS` | 评估 | 认领 |
| X30 | `caffeinate` 普通参数 | `caffeinate -i echo ARGS` | 放行 | 放行 |
| X31 | `chronic` | `chronic git ARGS` | 评估 | 认领 |
| X32 | `chronic` 普通参数 | `chronic echo ARGS` | 放行 | 放行 |
| X33 | `unbuffer` | `unbuffer -p git ARGS` | 评估 | 认领 |
| X34 | `unbuffer` 普通参数 | `unbuffer echo ARGS` | 放行 | 放行 |
| X35 | `xargs` | `xargs -0 git ARGS < /dev/null` | 评估 | 认领 |
| X36 | `xargs` 普通参数 | `xargs echo ARGS < /dev/null` | 放行 | 放行 |
| X37 | `watch` 拼成一行 | `watch -n 1 git ARGS` | 评估 | 认领 |
| X38 | `watch` 一个词的脚本 | `watch -n 1 'cd sub && git ARGS'` | 评估 | 认领 |
| X39 | `watch` 普通参数 | `watch -n 1 echo ARGS` | 放行 | 放行 |
| X40 | `parallel` 命令在 `:::` 之前 | `parallel git ARGS ::: 1` | 评估 | 认领 |
| X41 | `parallel` 参数就是命令 | `parallel ::: 'git ARGS'` | 评估 | 认领 |
| X42 | `parallel` 命令来自标准输入，当外部程序 | `parallel < jobs.txt; git ARGS` | 评估 | 认领 |
| X43 | `parallel` 普通参数 | `parallel echo ARGS ::: 1` | 放行 | 放行 |
| X44 | `find -exec` | `find . -maxdepth 0 -exec git ARGS \;` | 评估 | 认领 |
| X45 | `find` 第二个 `-exec` | `find . -maxdepth 0 -exec true \; -exec git ARGS \;` | 评估 | 认领 |
| X46 | `find -execdir` 目录不定 | `find . -maxdepth 0 -execdir git ARGS \;` | 判不出 | 判不出 |
| X47 | `find` 普通参数 | `find . -maxdepth 0 -exec echo ARGS \;` | 放行 | 放行 |
| X48 | `find` 的词在 `;` 之后回到 find | `find . -exec echo {} \; -name ARGS` | 放行 | 放行 |
| X49 | `sh -c` | `sh -c 'git ARGS'` | 评估 | 认领 |
| X50 | `sh -c` 普通参数 | `sh -c 'echo ARGS'` | 放行 | 放行 |
| X51 | `bash -lc` 合写 | `bash -lc "cd sub && git ARGS"` | 评估 | 认领 |
| X52 | `bash` 脚本文件的参数 | `bash deploy.sh ARGS` | 放行 | 放行 |
| X53 | `bash -c` 脚本是变量，当外部程序 | `bash -c "$X"; git ARGS` | 评估 | 认领 |
| X54 | `bash` 从管道读脚本，当外部程序 | `echo x \| bash; git ARGS` | 评估 | 认领 |
| X55 | `bash -n` 只查语法 | `bash -n <<< 'git ARGS'` | 放行 | 放行 |
| X56 | `zsh -o` 带值 | `zsh -o errexit -c 'git ARGS'` | 评估 | 认领 |
| X57 | `zsh` here-string | `zsh <<< 'git ARGS'` | 评估 | 认领 |
| X58 | `zsh` 普通参数 | `zsh -c 'echo ARGS'` | 放行 | 放行 |
| X59 | `dash -c` | `dash -c 'git ARGS'` | 评估 | 认领 |
| X60 | `dash` 普通参数 | `dash -c 'echo ARGS'` | 放行 | 放行 |
| X61 | `ksh -c` | `ksh -ec 'git ARGS'` | 评估 | 认领 |
| X62 | `ksh` 普通参数 | `ksh -c 'echo ARGS'` | 放行 | 放行 |
| X63 | `eval` 一个词的脚本 | `eval "git ARGS"` | 评估 | 认领 |
| X64 | `eval` 拼词 | `eval git ARGS` | 评估 | 认领 |
| X65 | `eval` 普通参数 | `eval echo ARGS` | 放行 | 放行 |
| X66 | `eval` 里换了目录 | `eval "cd sub"; git ARGS` | 判不出 | 判不出 |
| X67 | `eval` 脚本是变量，当外部程序，位置不变 | `eval "$X"; git ARGS` | 评估 | 认领 |
| X68 | `trap` 退出时才跑 | `trap 'git ARGS' EXIT` | 判不出 | 判不出 |
| X69 | `trap` 普通参数 | `trap 'echo ARGS' EXIT` | 放行 | 放行 |
| X70 | 三层嵌套 | `eval eval eval git ARGS` | 评估 | 认领 |
| X71 | 超过三层，第四层当外部程序 | `eval eval eval eval git ARGS` | 放行 | 放行 |
| X72 | 执行器套执行器 | `sudo -u root timeout 5 bash -c 'git ARGS'` | 评估 | 认领 |
| X73 | 子进程的脚本不认外层变量 | `W=sub; bash -c 'git -C "$W" ARGS'` | 判不出 | 判不出 |
| X74 | 表外命令 | `ssh host git ARGS` | 放行 | 放行 |
| X75 | 引号里的命令 | `grep -r "git ARGS" .` | 放行 | 放行 |
| X76 | `coproc` | `coproc git ARGS` | 评估 | 认领 |
| X77 | `coproc` 普通参数 | `coproc echo ARGS` | 放行 | 放行 |
| X76 | 命令词是运行期值 | `$G ARGS` | 放行 | 放行 |

拆词的样本（表四）：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| W01 | 已知值拆成命令与参数 | `G="git -C {repo}"; $G ARGS` | 评估 | 认领 |
| W02 | 拆出的 `-C` 指向非仓库 | `G="git -C {plain}"; $G ARGS` | 放行 | 探测 |
| W03 | 双引号里不拆 | `G="git -C {repo}"; "$G" ARGS` | 放行 | 放行 |
| W04 | 拆出的是选项 | `O="-C sub"; git $O ARGS` | 评估 | 认领 |
| W05 | zsh 读法：带空格的值是一个目录 | `D="sub x"; git -C $D ARGS` | 判不出 | 判不出 |
| W06 | 通配不展开 | `D="su*"; git -C $D ARGS` | 判不出 | 判不出 |
| W07 | 本行给 IFS 赋了字面量 | `IFS=:; G="git:-C:{repo}"; $G ARGS` | 评估 | 认领 |
| W08 | IFS 只作前缀赋值 | `G="git -C {repo}"; IFS=: true; $G ARGS` | 评估 | 认领 |
| W09 | IFS 的值判不出 | `IFS=$X; G="git -C {repo}"; $G ARGS` | 放行 | 放行 |
| W10 | 赋值不拆 | `H="git -C {repo}"; G=$H; $G ARGS` | 评估 | 认领 |
| W11 | export 的参数不拆 | `H="git -C {repo}"; export G=$H; $G ARGS` | 评估 | 认领 |
| W12 | 命令名之后的赋值形态照拆 | `H="x git"; env A=$H ARGS` | 评估 | 认领 |
| W13 | `bash -c` 的脚本拆词 | `bash -c 'G="git -C {repo}"; $G ARGS'` | 评估 | 认领 |
| W14 | `zsh -c` 的脚本不拆 | `zsh -c 'G="git -C {repo}"; $G ARGS'` | 放行 | 放行 |
| W15 | eval 随当前读法 | `G="git -C {repo}"; eval $G ARGS` | 评估 | 认领 |

heredoc 的样本（表四）：

| 编号 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|
| H01 | 交给 bash | `bash <<'EOF'⏎git ARGS⏎EOF` | 评估 | 认领 |
| H02 | 交给 sh，结束符不加引号 | `sh <<EOF⏎cd sub && git ARGS⏎EOF` | 评估 | 认领 |
| H03 | `<<-` 去掉制表符 | `zsh <<-EOF⏎⇥git ARGS⏎⇥EOF` | 评估 | 认领 |
| H04 | 经执行器交给 shell | `sudo -u root bash -s <<'EOF'⏎git ARGS⏎EOF` | 评估 | 认领 |
| H05 | 不加引号：正文由本行展开 | `W=sub; bash <<EOF⏎git -C $W ARGS⏎EOF` | 评估 | 认领 |
| H06 | 加引号：正文原样，子 shell 不认本行变量 | `W=sub; bash <<'EOF'⏎git -C "$W" ARGS⏎EOF` | 判不出 | 判不出 |
| H07 | 正文是运行期值，bash 当外部程序 | `bash <<EOF⏎$X⏎EOF⏎git ARGS` | 评估 | 认领 |
| H08 | 正文按 zsh 读法 | `zsh <<'EOF'⏎G="git -C {repo}"; $G ARGS⏎EOF` | 放行 | 放行 |
| H09 | 结束符只认整行 | `bash <<'EOF'⏎echo EOF is not the end⏎git ARGS⏎EOF` | 评估 | 认领 |
| H10 | 交给 cat 是数据 | `cat <<'EOF'⏎git ARGS⏎EOF` | 放行 | 放行 |
| H11 | 交给 python3 是数据 | `python3 - <<'EOF'⏎git ARGS⏎EOF` | 放行 | 放行 |
| H12 | shell 带脚本文件时是给脚本的数据 | `bash deploy.sh <<'EOF'⏎git ARGS⏎EOF` | 放行 | 放行 |
| H13 | `-c` 的脚本另有来源 | `bash -c true <<'EOF'⏎git ARGS⏎EOF` | 放行 | 放行 |
| H14 | 运算符那一行余下的是命令 | `cat <<'EOF' && git ARGS⏎x⏎EOF` | 评估 | 认领 |
| H15 | 一行两个 heredoc 依次取正文 | `cat <<A <<B⏎x⏎A⏎git ARGS⏎B` | 放行 | 放行 |
| H16 | 第二个交给 shell | `cat <<A; bash <<B⏎x⏎A⏎git ARGS⏎B` | 评估 | 认领 |
| H17 | 经管道交给 shell，正文是给 cat 的数据 | `cat <<'EOF' \| bash⏎git ARGS⏎EOF` | 放行 | 放行 |
| H18 | 命令替换里交给 cat 的 heredoc 是数据 | `echo "$(cat <<'EOF'⏎git ARGS⏎EOF⏎)"` | 放行 | 放行 |

两种读法的样本（第三次交叉复核的每个例子，以及 2026-11-30 裁定涉及的每种看不见内容的脚本渠道（R32–R38）与管道、后台里的 eval（R39–R42），第四次复核的值已知的脚本（R43–R45）与随执行器交出去的前缀赋值（R46–R50），在 bash、zsh 两种读法下各一行；`TestReadingTable` 把读法限定为那一行的读法跑出 S4、S5，再用两种读法一起跑，核对结论是两行里更严的那个）：

| 编号 | 读法 | 形态 | 命令 | S4 | S5 |
|---|---|---|---|---|---|
| R01 | bash | `&` 前的 `&&` 链整条进后台 | `cd {plain} && true & git ARGS` | 评估 | 认领 |
| R01 | zsh | `&` 只让最后一条管道进后台 | `cd {plain} && true & git ARGS` | 放行 | 探测 |
| R02 | bash | 管道末段在子 shell 里 | `true \| cd {plain}; git ARGS` | 评估 | 认领 |
| R02 | zsh | 管道末段在本 shell 里，换了位置 | `true \| cd {plain}; git ARGS` | 判不出 | 判不出 |
| R03 | bash | 后台的花括号 | `{ cd {plain}; } & git ARGS` | 评估 | 认领 |
| R03 | zsh | 后台的花括号 | `{ cd {plain}; } & git ARGS` | 评估 | 认领 |
| R04 | bash | 参数位置上的 `.` 不是 source | `G=git; if git add .; then $G ARGS; fi` | 评估 | 认领 |
| R04 | zsh | 参数位置上的 `.` 不是 source | `G=git; if git add .; then $G ARGS; fi` | 评估 | 认领 |
| R05 | bash | 拆开的 `-C` 不是切分支 | `D="sub x"; git -C $D switch topic; git ARGS` | 评估 | 认领 |
| R05 | zsh | 先切分支再提交 | `D="sub x"; git -C $D switch topic; git ARGS` | 评估 | 切换 |
| R06 | bash | 循环里 eval 拆开的 `-C` | `for b in topic; do D="sub x"; eval 'git -C $D switch $b'; git ARGS; done` | 评估 | 认领 |
| R06 | zsh | 循环里 eval 先切分支 | `for b in topic; do D="sub x"; eval 'git -C $D switch $b'; git ARGS; done` | 评估 | 切换 |
| R07 | bash | 空值选项不产生词 | `O=""; git $O ARGS` | 评估 | 认领 |
| R07 | zsh | 空值选项不产生词 | `O=""; git $O ARGS` | 评估 | 认领 |
| R08 | bash | 空值前缀不产生词 | `P=""; $P git ARGS` | 评估 | 认领 |
| R08 | zsh | 空值前缀不产生词 | `P=""; $P git ARGS` | 评估 | 认领 |
| R09 | bash | 带引号的空值是一个词 | `O=""; git "$O" ARGS` | 放行 | 放行 |
| R09 | zsh | 带引号的空值是一个词 | `O=""; git "$O" ARGS` | 放行 | 放行 |
| R10 | bash | `--work-tree` 不换仓库 | `git --work-tree={plain} ARGS` | 评估 | 认领 |
| R10 | zsh | `--work-tree` 不换仓库 | `git --work-tree={plain} ARGS` | 评估 | 认领 |
| R11 | bash | 前缀 `GIT_WORK_TREE` 不换仓库 | `GIT_WORK_TREE={plain} git ARGS` | 评估 | 认领 |
| R11 | zsh | 前缀 `GIT_WORK_TREE` 不换仓库 | `GIT_WORK_TREE={plain} git ARGS` | 评估 | 认领 |
| R12 | bash | `--git-dir` 在全部 `-C` 之后算 | `git --git-dir=../main/.git -C {plain} ARGS` | 评估 | 认领 |
| R12 | zsh | `--git-dir` 在全部 `-C` 之后算 | `git --git-dir=../main/.git -C {plain} ARGS` | 评估 | 认领 |
| R13 | bash | 前缀 `GIT_DIR` 定仓库 | `GIT_DIR={repo}/.git git -C {plain} ARGS` | 评估 | 认领 |
| R13 | zsh | 前缀 `GIT_DIR` 定仓库 | `GIT_DIR={repo}/.git git -C {plain} ARGS` | 评估 | 认领 |
| R14 | bash | git 目录不叫 `.git` | `git --git-dir={plain} ARGS` | 判不出 | 判不出 |
| R14 | zsh | git 目录不叫 `.git` | `git --git-dir={plain} ARGS` | 判不出 | 判不出 |
| R15 | bash | 本行把 `GIT_DIR` 赋成变量 | `export GIT_DIR={repo}/.git; git -C {plain} ARGS` | 判不出 | 判不出 |
| R15 | zsh | 本行把 `GIT_DIR` 赋成变量 | `export GIT_DIR={repo}/.git; git -C {plain} ARGS` | 判不出 | 判不出 |
| R16 | bash | 带值的全局选项连值跳过 | `git --namespace x ARGS` | 评估 | 认领 |
| R16 | zsh | 带值的全局选项连值跳过 | `git --namespace x ARGS` | 评估 | 认领 |
| R17 | bash | 脚本来自文件重定向，当外部程序 | `bash <x.sh` | 放行 | 放行 |
| R17 | zsh | 脚本来自文件重定向，当外部程序 | `bash <x.sh` | 放行 | 放行 |
| R18 | bash | 脚本来自管道，当外部程序 | `cat x.sh \| bash` | 放行 | 放行 |
| R18 | zsh | 脚本来自管道，当外部程序 | `cat x.sh \| bash` | 放行 | 放行 |
| R19 | bash | 描述符 3 的 heredoc 不是标准输入 | `bash <<'S' 3<<'D'⏎git ARGS⏎S⏎x⏎D` | 评估 | 认领 |
| R19 | zsh | 描述符 3 的 heredoc 不是标准输入 | `bash <<'S' 3<<'D'⏎git ARGS⏎S⏎x⏎D` | 评估 | 认领 |
| R20 | bash | 标准输入只有描述符 3 的 heredoc，正文是数据 | `bash 3<<'D'⏎git ARGS⏎D` | 放行 | 放行 |
| R20 | zsh | 标准输入只有描述符 3 的 heredoc，正文是数据 | `bash 3<<'D'⏎git ARGS⏎D` | 放行 | 放行 |
| R21 | bash | 命令替换 | `echo "$(git ARGS)"` | 评估 | 认领 |
| R21 | zsh | 命令替换 | `echo "$(git ARGS)"` | 评估 | 认领 |
| R22 | bash | 反引号 | `echo ‵git ARGS‵` | 评估 | 认领 |
| R22 | zsh | 反引号 | `echo ‵git ARGS‵` | 评估 | 认领 |
| R23 | bash | 赋值里的命令替换 | `X=$(git ARGS)` | 评估 | 认领 |
| R23 | zsh | 赋值里的命令替换 | `X=$(git ARGS)` | 评估 | 认领 |
| R24 | bash | 进程替换 | `diff <(git ARGS) /dev/null` | 评估 | 认领 |
| R24 | zsh | 进程替换 | `diff <(git ARGS) /dev/null` | 评估 | 认领 |
| R25 | bash | 命令替换从命令所在的位置读起 | `cd {plain} && echo "$(git ARGS)"` | 放行 | 探测 |
| R25 | zsh | 命令替换从命令所在的位置读起 | `cd {plain} && echo "$(git ARGS)"` | 放行 | 探测 |
| R26 | bash | 命令替换里的 cd 出不来 | `echo "$(cd {plain}) $(git ARGS)"` | 评估 | 认领 |
| R26 | zsh | 命令替换里的 cd 出不来 | `echo "$(cd {plain}) $(git ARGS)"` | 评估 | 认领 |
| R27 | bash | 不加引号的 heredoc 里的命令替换由本行执行 | `cat <<EOF⏎$(git ARGS)⏎EOF` | 评估 | 认领 |
| R27 | zsh | 不加引号的 heredoc 里的命令替换由本行执行 | `cat <<EOF⏎$(git ARGS)⏎EOF` | 评估 | 认领 |
| R28 | bash | 加引号的 heredoc 里是数据 | `cat <<'EOF'⏎$(git ARGS)⏎EOF` | 放行 | 放行 |
| R28 | zsh | 加引号的 heredoc 里是数据 | `cat <<'EOF'⏎$(git ARGS)⏎EOF` | 放行 | 放行 |
| R29 | bash | 命令替换另计层数，4 层照读 | `echo $(echo $(echo $(echo $(git ARGS))))` | 评估 | 认领 |
| R29 | zsh | 命令替换另计层数，4 层照读 | `echo $(echo $(echo $(echo $(git ARGS))))` | 评估 | 认领 |
| R30 | bash | `--version` 什么也不跑 | `bash --version` | 放行 | 放行 |
| R30 | zsh | `--version` 什么也不跑 | `bash --version` | 放行 | 放行 |
| R31 | bash | 命令替换嵌套超过 8 层，第九层当外部程序 | `echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(git ARGS)))))))))` | 放行 | 放行 |
| R31 | zsh | 命令替换嵌套超过 8 层，第九层当外部程序 | `echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(git ARGS)))))))))` | 放行 | 放行 |
| R32 | bash | 运行期值的 `bash -c` 当外部程序，之后照读 | `bash -c "$X" && git ARGS` | 评估 | 认领 |
| R32 | zsh | 运行期值的 `bash -c` 当外部程序，之后照读 | `bash -c "$X" && git ARGS` | 评估 | 认领 |
| R33 | bash | 运行期值的 eval 当外部程序，命令替换照读 | `eval "$(cat x.sh)" && git ARGS` | 评估 | 认领 |
| R33 | zsh | 运行期值的 eval 当外部程序，命令替换照读 | `eval "$(cat x.sh)" && git ARGS` | 评估 | 认领 |
| R34 | bash | 文件重定向的脚本当外部程序，之后照读 | `bash <x.sh && git ARGS` | 评估 | 认领 |
| R34 | zsh | 文件重定向的脚本当外部程序，之后照读 | `bash <x.sh && git ARGS` | 评估 | 认领 |
| R35 | bash | 管道喂的脚本当外部程序，之后照读 | `cat x.sh \| bash; git ARGS` | 评估 | 认领 |
| R35 | zsh | 管道喂的脚本当外部程序，之后照读 | `cat x.sh \| bash; git ARGS` | 评估 | 认领 |
| R36 | bash | 嵌套超限的 eval 不改位置 | `cd sub && eval eval eval eval true; git ARGS` | 评估 | 认领 |
| R36 | zsh | 嵌套超限的 eval 不改位置 | `cd sub && eval eval eval eval true; git ARGS` | 评估 | 认领 |
| R37 | bash | 第 17 个执行器当外部程序 | `nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice git ARGS` | 放行 | 放行 |
| R37 | zsh | 第 17 个执行器当外部程序 | `nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice git ARGS` | 放行 | 放行 |
| R38 | bash | 16 个执行器照读 | `nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice git ARGS` | 评估 | 认领 |
| R38 | zsh | 16 个执行器照读 | `nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice nice git ARGS` | 评估 | 认领 |
| R39 | bash | 管道前段的 eval 改不了本 shell 的变量 | `W=sub; eval true \| cat; git -C "$W" ARGS` | 评估 | 认领 |
| R39 | zsh | 管道前段的 eval 改不了本 shell 的变量 | `W=sub; eval true \| cat; git -C "$W" ARGS` | 评估 | 认领 |
| R40 | bash | 管道中段的 eval 改不了本 shell 的变量 | `W=sub; true \| eval true \| cat; git -C "$W" ARGS` | 评估 | 认领 |
| R40 | zsh | 管道中段的 eval 改不了本 shell 的变量 | `W=sub; true \| eval true \| cat; git -C "$W" ARGS` | 评估 | 认领 |
| R41 | bash | 管道末段的 eval 在子 shell 里 | `W=sub; true \| eval true; git -C "$W" ARGS` | 评估 | 认领 |
| R41 | zsh | 管道末段的 eval 在本 shell 里，变量不可信 | `W=sub; true \| eval true; git -C "$W" ARGS` | 判不出 | 判不出 |
| R42 | bash | 后台的 eval 改不了本 shell 的变量 | `W=sub; eval true & git -C "$W" ARGS` | 评估 | 认领 |
| R42 | zsh | 后台的 eval 改不了本 shell 的变量 | `W=sub; eval true & git -C "$W" ARGS` | 评估 | 认领 |
| R43 | bash | 值已知的 `bash -c` 照读 | `CMD="git ARGS"; bash -c "$CMD"` | 评估 | 认领 |
| R43 | zsh | 值已知的 `bash -c` 照读 | `CMD="git ARGS"; bash -c "$CMD"` | 评估 | 认领 |
| R44 | bash | 值已知的 eval 照读 | `CMD="git ARGS"; eval "$CMD"` | 评估 | 认领 |
| R44 | zsh | 值已知的 eval 照读 | `CMD="git ARGS"; eval "$CMD"` | 评估 | 认领 |
| R45 | bash | 值已知的 here-string 照读 | `CMD="git ARGS"; bash <<< "$CMD"` | 评估 | 认领 |
| R45 | zsh | 值已知的 here-string 照读 | `CMD="git ARGS"; bash <<< "$CMD"` | 评估 | 认领 |
| R46 | bash | 前缀 `GIT_DIR` 随 `bash -c` 交出去 | `GIT_DIR={repo}/.git bash -c 'git -C {plain} ARGS'` | 评估 | 认领 |
| R46 | zsh | 前缀 `GIT_DIR` 随 `bash -c` 交出去 | `GIT_DIR={repo}/.git bash -c 'git -C {plain} ARGS'` | 评估 | 认领 |
| R47 | bash | 两层 `bash -c` 一路继承 | `GIT_DIR={repo}/.git bash -c "bash -c 'git -C {plain} ARGS'"` | 评估 | 认领 |
| R47 | zsh | 两层 `bash -c` 一路继承 | `GIT_DIR={repo}/.git bash -c "bash -c 'git -C {plain} ARGS'"` | 评估 | 认领 |
| R48 | bash | 子进程里的命令替换继承 | `GIT_DIR={repo}/.git bash -c 'echo $(git -C {plain} ARGS)'` | 评估 | 认领 |
| R48 | zsh | 子进程里的命令替换继承 | `GIT_DIR={repo}/.git bash -c 'echo $(git -C {plain} ARGS)'` | 评估 | 认领 |
| R49 | bash | 前缀 `GIT_COMMON_DIR` 随 `bash -c` 交出去 | `GIT_COMMON_DIR={plain} bash -c 'git ARGS'` | 判不出 | 判不出 |
| R49 | zsh | 前缀 `GIT_COMMON_DIR` 随 `bash -c` 交出去 | `GIT_COMMON_DIR={plain} bash -c 'git ARGS'` | 判不出 | 判不出 |
| R50 | bash | 交给 eval 的前缀 `GIT_DIR` 导没导出随 shell | `GIT_DIR={repo}/.git eval 'git -C {plain} ARGS'` | 判不出 | 判不出 |
| R50 | zsh | 交给 eval 的前缀 `GIT_DIR` 导没导出随 shell | `GIT_DIR={repo}/.git eval 'git -C {plain} ARGS'` | 判不出 | 判不出 |

rm 的相对操作数不在这几张表里：目录写成变量时一律判不出，其余判不出的目录只在点名 worktree 容器时拦（§3.1、§7.1 第 4 条）。

## 4. 评估

### 4.0 一个总期限

读命令行时的每次磁盘访问（目录是否存在、路径解析、列目录、展开通配），评估时的每个 git 子进程、每读一个目录项、每统计一个文件，开始之前都检查 hook 的同一个截止时间；到点就按超时拦下，文案写明卡在哪一步（读命令行时：哪个目录；评估时：哪个 git 探测或哪个目录）。外接盘、网络盘响应慢时，hook 在期限内答复，不会被 Claude Code 在 5 秒时杀掉后放行。读命令行本身是线性的，每读 256 个字符也看一次同一个期限。S4 先对去掉引号与反斜杠的命令做一次线性扫描，没有 worktree、branch、update-ref、rm 这些词就不读（S5 同理只在有 commit 时读）；命令超过 64 KB（`MAX_LINE`；21 天 127,951 条真实命令里最长 18,815 字符，之后本机会话记录里 97,584 条连 heredoc 在内没有一条超过）不读，按行里的词归守卫，S4 直接按判不出拦。

期限只在步与步之间检查，打断不了一次卡住的系统调用（挂起的外接盘上列一次目录、读一次文件），也打断不了两次检查之间的一段长计算。所以 hook 进程（脚本入口）的第一批语句武装一个看门狗线程并读入这次工具调用，先于除 `shell_lexer.py` 之外的任何读文件、除最小标准库与它之外的任何 import（插件副本的让位检查要读 settings.json，也排在它之后）。`shell_lexer.py` 只用标准库，在武装之前载入：看门狗要靠它判这一行归哪个守卫；它的载入卡住，与标准库导入卡住同属 §7.2 第一条。

计时起点与余量：

- 期限与看门狗都从系统记录的进程启动时刻算起，与宿主的 5 秒是同一个起点：macOS 读 sysctl 的 `p_starttime`，Linux 读 `/proc/self/stat`，读不到（其他平台）退回模块导入时刻。
- 期限 3.5 秒，看门狗 3.75 秒。看门狗晚 0.25 秒，守卫自己的期限检查能答复时先答复。
- 余量 = 宿主上限 5 秒 − 看门狗 3.75 秒 = 1.25 秒，装下看门狗线程被调度、主流程还没问时自己判归哪个守卫、写答复与退出。
- 自己判的耗时有上界：超过 64 KB 不读；一次判断连同交出去的脚本最多读 128 KB，每条简单命令另按 32 个字符计（`_READ_LIMIT`、`_PART_COST`），超过就按行里的词归守卫（与词法出错时相同）。读之前先计费：一行按读的样子计（heredoc 改写成交给命令的那个词，正文每个字节记两个十六进制字符，一个 4 字节的字符就是 8 个），计完才切分；每条简单命令在切词之前计。读本身是线性的：正在读的词只在读完时拼一次；`((` 按 bash 语法判（`_COMMAND_LEADERS`，bash 5 实测核对）：只有在命令开头，或这一段前面只有在本 shell 里可以接命令的保留字（`!`、`{`、`if`、`elif`、`then`、`else`、`while`、`until`、`do`、`time` 及其 `-p`、`--`）时才是算术命令（`coproc` 不算：它是执行器，交出去的命令在它自己的子 shell 里跑，里面的赋值改不了本 shell 的变量，§3.5 表三），`for((` 在同样的位置是 C 风格循环头；跟在其他任何词后面（`echo((1))`、`env((x))`、`A=1 ((x))`），不论长短，bash 都报语法错误，这里不当算术命令。前面的词是否都是这类保留字，随读随记，只对不长于最长保留字的词去比，所以判一次是常数时间。2026-12-07 本机（1 分钟负载 27–42）实测：第三轮审查构造的 65,437 字符行（heredoc 的运算符后贴 3 万个 `(`）看门狗答复从 1.39 秒、1.04 秒（审查实测）降到 0.001 秒；`cat` 后贴 6.5 万个 `(` 从 6.9 秒降到 0.04 秒；同长的普通行 0.03 秒。第二轮已修：嵌套算术 53 秒后递归溢出，`bash -c "$(…)"` 套娃 41 秒，改后贴近上限的 24 种构造行最长 0.13 秒。主流程读命令行同样线性：管道里每条命令不再复制排在它前面的命令（1.3 万段的管道从 11.8 秒降到 0.3 秒，与底座相同），命令词之前的已知变量只在第一次展开时判一次是不是赋值词。
- 解释器启动的耗时已在计时之内，不占余量。若从导入时刻计时，启动慢时它会整段加在 3.75 秒之上。
- 2026-11-29 实测：起与核数相同（12）或两倍的忙循环进程，整机 1 分钟负载 50–113，从外部量 hook 总耗时，每档各 10 次：
  - 启动到脚本第一行：最长 2.37 秒；
  - 注入卡住的列目录后，hook 总耗时 3.75–3.77 秒，没有一次超过 5 秒；
  - 3.75 秒之后的答复与退出：最长 0.02 秒；
  - 同样条件下，改前从导入时刻计时：30 次里 3 次超过 5 秒，最长 6.40 秒，启动最长 3.65 秒。
- 宿主上限、实测启动尾部或答复耗时变化时，按上式重算：触发点 ≤ 5 秒 − 调度与答复的实测上限 − 安全量，期限比触发点早 0.25 秒。

看门狗的答复：

- 期限再过 0.25 秒守卫阶段还没答复，看门狗就替正在评估的守卫写出答复，然后 `os._exit`：
  - 为谁答复：正在评估的守卫；还没有守卫开始时，是这次调用上第一个还没答复的守卫（`_guards_due`，即 `shell_lexer.guards_due`：Bash 命令行里按命令词与 git 子命令认出拆除就是 S4，认出提交就是 S5，各带认出的依据；引号里的字，比如 `-m` 的说明，不算命令）。去掉引号与反斜杠后没有 worktree、branch、update-ref、单独的 rm（S4）或 commit（S5）的行不读（`_named_guards`）。
  - 归哪个守卫只有这一个判断：主流程在守卫开始之前问它；看门狗到点时主流程还没问（脚本还没载完：某个 import 卡住，或整机饱和到解释器启动与编译就用掉了预算），就自己问同一个函数，「卡在」写「载入守卫代码」。`shell_lexer.py` 在武装之前已载入，所以导入卡住时也答得出。载完之前不另按词判：那样在 worktree 目录里跑的命令、只删一个文件的 rm 曾在整机饱和时被当成拆除拦下（任务 a13520b9）。
  - 命令行没写明要跑什么的写法，行里有这个守卫的词就算可能：命令词或 git 子命令是运行期值；`git worktree` 的动作、`git branch` 与 `git update-ref` 在 `--` 之前的词是运行期值（`A=remove; git worktree "$A" wt`、`A=-D; git branch "$A" topic`，walk 展开同一行的赋值后照常判）；git 子命令是本行用 `-c alias.<名>`（或 `--config-env`）定义的别名；本行用 alias 定义了命令（带 `名=值` 的参数；不带参数的 `alias` 只是列出）。rm 只在 `--` 之前的运行期值算可能（可能是 `-r`），`rm -- "$tmp"` 不算。没有这些词的照旧不算（`eval "$(ssh-agent -s)"`、`IFS= read -r x; "$PYTHON" -V`）。这只决定归哪个守卫：载完之后由 walk 判定，载完之前到点就按超时拦。
  - 读不了的行按行里的词归守卫，依据写明原因：超过 64 KB、超过上面的读取上限、词法出错（看门狗原先在这里静默放行）。主流程载完之后为计划重读这一行时出错，答复与看门狗相同：S4 拦（「读这条命令时出错（类型）」），S5 提示没有查完、不拦（S5 不是拆除类守卫，口径与看门狗的 S5 答复一致，Leader 2026-12-07 认可）；原先异常逸出，hook 带着报错退出，宿主照样执行（第三轮审查）。
  - S4：超时拦截，退出码 2。「卡在」写看门狗看到的那一步（读命令行时是正在访问的目录，评估时是正在跑的 git 探测、正在读的目录或正在比对的引用）。末尾写「判为拆除的依据：…」，例如「git branch 带删除参数（-D）」「rm 带递归参数（-rf）」；读命令行超时与评估超时的拦截也带这一句。
  - S5：「分支所有权检查未能完成，未拦截」的提示，退出码 0，不会静默；S5 超时从不拦（任务 3adfedf9 维护者裁定）。
  - 都不是：输出已收集的提示，退出码 0。
  - 答复不依赖任何可能阻塞的东西：文案是武装时就有的静态文本（中文），在内存里拼成文档，不加载通知模块、不读通知记录，一次写完再 `os._exit`。拦截只带 deny、给模型的说明与 stderr，不带给用户的那一行：用户提示只有 user_notice 一个出口（I22），看门狗不能等它；宿主照样拦下。
  - 启动本身就超过 3.75 秒时，看门狗一武装就答复：命令若还没读到，只能什么也不说、退出 0，与被宿主在 5 秒杀掉的结果相同。
- 谁来写只有一个原子决定（`claim`）。主流程写拦截时先渲染好文档（这一步要加载通知模块、读通知记录，可能卡住，看门狗此时仍在），再取得写权并一次写出；守卫阶段结束时也取得写权。看门狗已在答复时，主流程不写、等它退出；主流程已取得写权时，看门狗不写、直接结束。一次运行只有一份输出。
- 守卫阶段之后的提醒（HTTP）各请求自有超时，不归看门狗管。
- 守卫自己的期限检查仍保留：能答复时答复得更完整（已完成的探测及耗时），看门狗只兜底。
- 看门狗靠主线程在系统调用里、或在 Python 字节码之间让出 GIL 才能运行；一段持有 GIL 的 C 代码它打断不了，守卫里没有长时间的这种代码。
- 一行删上千条引用、仓库里有数万条引用时，逐条比对是一段纯计算（实测 1500 条对 41,500 条约数秒），期限检查进不去，原先 hook 会超过 5 秒；看门狗让它在期限内按超时拦下。

### 4.1 探测顺序与次数（A4）

预算只有几秒，整机可能满载，所以先跑决定拦不拦的探测，能合并的合并：

| 目标 | 拦截性探测 | 说明 |
|---|---|---|
| `git worktree remove` 的操作数 | 1：`worktree list --porcelain`（每个目录一次） | 按 git 的读法找出它指的 worktree：先当路径后缀（在目录边界上、在仓库的 worktree 里唯一，如从主 checkout 写 `s4-relax`），再当从执行目录出发的路径；大小写折叠与否两种读法都算，同名的现有目录也照旧评估。git 不回答就判不出、拦；解析落空时，操作数是普通路径（git 与守卫读法一致，git 也找不到）就放行，还带着 shell 语法就按判不出拦 |
| 链接 worktree，HEAD 附着 | 2：`rev-parse`（一次给出是否工作区、公共 git 目录、顶层目录、HEAD）、`status --porcelain --ignored -z .` | 「这条分支是不是这些 commit 的唯一引用」只是提示，放在全部拦截性探测之后，剩余预算不足 1 秒就不查 |
| 链接 worktree，HEAD 游离 | 再加 `for-each-ref`（同一仓库只跑一次）与 `rev-list` | |
| 自带 `.git` 的独立仓库 | 同上，证据只认远端跟踪引用 | 本地引用会随目录一起消失 |
| 同一仓库的若干引用 | 每个执行目录一次 `rev-parse --git-common-dir`，再每仓库一次 `for-each-ref` 与一次联合 `rev-list` | 「同一仓库」按 git 公共目录认，不按执行目录：`git branch -D a; git -C src branch -D b` 在同一仓库时 a、b 不能互相作证。联合结果非空才逐条归因；13 个分支从 56 次降到 3 次 |
| 只有普通 `-d`、HEAD 附着 | 2：`rev-parse`、`symbolic-ref` | 见 §4.3 |

合并探测在旧版 git、未出生的 HEAD、不在工作区等情形会失败，这时退回逐项探测，判据不变。

### 4.2 worktree 里有什么是 git 兜不住的（D1–D3）

- 未提交或已修改的文件（已跟踪文件被清空也算）、未跟踪的普通文件：算，拦；只有数据为 0 字节的未跟踪或被忽略的普通文件不算（见下文空文件一条）。
- 被忽略的内容：内置可再生名单（缓存与构建产物，含 `test-results`、`playwright-report`、`.hypothesis`，D2；`screenshots` 不在内）与仓库清单（§5，D1）列出的不算，其余都算。
- 软链接不算（D3），被忽略与未跟踪两种状态都适用：删 worktree 删的是链接，不跟进指向的内容；指向 worktree 内部的，目标作为普通条目另行评估。git 对指向目录的软链接不匹配 `node_modules/` 这样带斜杠的忽略规则，会显示成 `?? node_modules`，这里同样不算。
- 未跟踪或被忽略的普通文件，数据为 0 字节的，不算（任务 a13520b9）：放行时在提醒里列为「x（空文件）」。已跟踪文件被清空仍算改动；读不了的文件算。扩展属性不看（macOS 的资源叉、Linux 的 user.* 属性），列为 §7.2 的剩余风险：macOS 的 Python 列不出扩展属性，检查在那里无效；SELinux 主机上每个文件都带 security.selinux，检查会让空文件一律照拦。
- git 折叠显示的目录（`!! data/`、`?? new/`）往下读，边读边计数，读到第 2000 项即停（不先列出整个目录）：只含软链接、空文件、可再生条目与空目录的，不算；含别的普通文件的，列出这些文件；超过上限或读不了的，整个目录算。
- 放行时，提醒里列出随拆除一起删掉、但不算待保护的内容（软链接及其指向、空文件、按清单视为可再生的目录及其文件数与大小）。

### 4.3 普通 `branch -d` 交给 git（D4）

只带 `-d`/`--delete`（可加 `-q`），不带 `-D`、`-f`/`--force`、`-r`/`--remotes`，同一行里也没有任何一处以强删形态（`-D`、`-f`、`--force`、`-df` 等）或 `update-ref -d` 删同一个引用（例如 `git branch -d x || git branch -D x`），同一行里在它之前也没有可能移动或游离 HEAD 的 git 命令（checkout/switch 切换、reset、rebase、bisect、pull、`commit --amend`、`worktree add --detach`；`submodule update/foreach` 只影响它执行位置以外的位置，即子模块；merge 不算，见下），且这个引用的每一处 `-d` 所在的 worktree 都 HEAD 附着时，不做可达性探测（HEAD 是每个执行位置——cwd 或 `-C`——各自的属性，探测可以按仓库合并，附着与否不能；任一处游离，该引用走完整探测）：git 只在分支已并入 HEAD 或其上游时才删，附着状态下这两者都是删除后仍在的引用，与 S4 的判据一致。这也让「同一行先 `merge --ff-only X` 再 `branch -d X`」不再被静态评估误拦：merge 只把附着 HEAD 的分支往前推、从不游离 HEAD，「并入 HEAD」仍等于「被一条留下来的引用到达」，所以 merge 不在上面的清单里。

这些引用仍计入整行的排除并集：同一行另有 `-D` 或 `-r` 删除时，不能拿它们作证。

三个边界由测试在真实 git 上钉死：HEAD 游离时（已并入游离 HEAD 的分支 git 照删，commit 只剩游离 HEAD 可达）走完整探测；只并入上游时 git 照删、上游仍可达，放行；`-r` 删除远端跟踪引用时 git 不做合并检查，走完整探测。

残余：同一行先切到游离 HEAD 再 `-d`，按附着处理（静态评估看不到切换之后的状态）。reflog 默认保留 30 天以上，离开游离 HEAD 时 git 会警告。

## 5. 可再生清单 `.aiteam-regenerable`

仓库根目录的被跟踪文件，列出可以随 worktree 一起删掉的被忽略内容。

```
# 每行一个条目；# 开头是注释，空行忽略
app/web/screenshots      # 相对仓库根目录的路径，覆盖它本身及其下的一切
**/out                   # 任意深度上名为 out 的路径（可多段：**/a/b）
var/                     # 末尾斜杠可有可无
```

- 读两份**已提交**的版本取并集：目标 worktree 的 `HEAD:.aiteam-regenerable` 与主 checkout 的 `main-worktree/HEAD:.aiteam-regenerable`（一次 `git cat-file --batch`，只在有需要它判断的被忽略条目时才读）。输出按行解析，不按头部的字节数切片（文本模式会把 CRLF 换成 LF）；CRLF、BOM、末尾无换行都按同一份内容读；对象不是 blob 或总量超过两份上限（各 64 KB）时，整份清单不生效。目标 worktree 里的清单改了没提交，worktree 本身就是脏的，照拦；主 checkout 里改了没提交的，不生效。
- 只对被忽略的内容生效，对未跟踪、已修改的文件永不生效。
- 拒绝的条目：`.`、`*`、`**`、`**/`、绝对路径、含 `..` 或 `.` 段、含通配字符（`**/` 前缀除外）。被拒的条目不生效，在拦截与放行提醒里点名。
- 会放过什么：仓库主人列进去的目录里恰好有只此一份的内容。所以写具体目录，不写宽泛的上级目录；放行提醒会列出按清单跳过了哪些目录及大小。

## 6. 拦截文案

每次拦截：用户看到一行（`blocked_teardown`，变体 `unsaved` / `unverified` / `timeout`，见 docs/user-notice-design.md E19），模型收到 `[OS BLOCK]` 说明（additionalContext，并写 stderr 兜底）。说明里：

- 脏状态列出前几条 status 行；被忽略内容列出每项的文件数与大小、软链接及其指向，并提示可以写进清单（A2）。
- 分支删除区分「删除分支」（`-d`）、「强删分支」（`-D`/`-f`）、「删除远端跟踪分支」（`-r`）与「删除引用」（`update-ref -d`）（A2）。
- 读不出的目标说明是哪个变量、为什么不可信，并给出可改写的形式（A2）。
- 超时说明整机负载（1/5/15 分钟）、核数、已完成的每个探测及耗时、被截止时间打断的探测、超时时在评估哪个目标；不调大预算（A3）。
- 能确定目标的拦截附一行用户可直接在自己终端执行的完整命令，并注明 Claude 不要执行（A5）。

确认放行通道（D6/D7：hook 返回 `ask`，只对评估完成、列得出清单的拦截开放）依赖真人点弹框的实测，本轮未实现，见 §7.2。

## 7. 剩余风险与未做

### 7.1 剩余风险（维护者 2026-11-29 裁定划入，不修）

S4 防的是失手，不是对抗。下面九条都要特意构造或极少出现，修掉的代价是更多误拦或更多解析特例，所以留下：

1. `-C "~/repo"` 这类带引号的波浪号会被守卫当成家目录展开，shell 却按字面传给 git。不修：分词后已分不出词里的 `~` 是否带过引号，为此给所有路径保留原始引号形态，改动面远大于收益；这个写法本身就会让 git 报找不到目录。
2. `then time(` 在 `time` 与 `(` 之间不留空格时，不会被认成子 shell。不修：这种写法在真实命令里没有出现过；补上要在逐字符读命令行时再加一种词边界特判。
3. HEAD 附着时先快进合并，同一行再删掉接收合并的那条分支，被 `-d` 删掉的分支 commit 可能只剩已删分支的 reflog。不修：merge 不游离 HEAD，若把它列为移动 HEAD 的命令，D4 专门解掉的「`merge --ff-only X && branch -d X`」会重新被拦；接收分支正被检出，git 不许直接删，要删得在别的位置用 `-D`（那一处照样做完整探测）或用 `-d`（git 自己会因未并入而拒绝，除非已并入其上游）；reflog 也可以找回。
4. `cd 目录; rm -rf 目标`（`;` 连接）在 cd 失败后会在原目录执行 rm。不修：对 rm 一律按「目录判不出」拦，21 天真实命令回放会多出约 385 次临时目录误拦；点名 worktree 容器或整行提到 worktree 目录时仍拦。
5. `let` 的间接赋值（如 `let "$name=1"`、数组下标里的赋值）。不修：表达式带 `$`、`[` 时已整体遗忘全部变量；剩下的间接形态需要求值才知道写哪个变量。
6. 同一条 git 命令重复写 `-C`。不修：按顺序逐个解析，结果与 git 一致；只在多个 `-C` 中混有运行期值且相对路径互相依赖时才可能读错，真实命令里没有出现过。
7. 一行删上千条引用、仓库又有几万条引用时，引用比对是删除数乘以引用数的纯计算，会用完期限。不修：看门狗在期限内按超时拦下，文案写明卡在比对，不会因为 hook 超时而放行（维护者 2026-11-30 裁定划入）。
8. 两个分支互相把对方设为上游，用一条 `git branch -d A B` 同时删掉，git 对每一条都判「已并入上游」，两条可能一并删掉 commit 的最后一个引用。不修：要特意构造，reflog 还能找回（维护者 2026-11-30 裁定划入）。
9. 仓库根的 `.aiteam-regenerable` 单份超过 64 KB 时仍然生效。不修：清单由仓库自己提交，读取是一次 `cat-file --batch`，期限照管（维护者 2026-11-30 裁定划入）。

### 7.2 未做

- 入口的标准库导入本身卡住（看门狗武装之前，或读到工具调用之前）时，hook 静默退出 0。不修（2026-11-29 交代划入剩余风险）：看门狗已排在第一批语句，它之前只剩解释器自身与最小标准库的导入，以及它判归哪个守卫要用的 `shell_lexer.py`（只用标准库，与 hook 文件在同一目录），再往前没有可挂钩的地方。
- 读完工具调用之后的导入卡住不在上一条里：看门狗问主流程同一个问题，判这一行归哪个守卫（§4.0）。
- 分支的改动已 cherry-pick 到别处（提交号变了）时，`git branch -D` 照拦「只能从这条引用到达」。不做补丁等价放行（任务 a13520b9 范围调整）：安全放行要保留原始补丁字节（换行与行尾空白都不能归一）、核对改动落在哪里（patch-id 不看行号），还要排除同一条命令先改写作证的引用（先回退 master、先 prune 远端引用），代价大；集成改为变基后快进，分支从 master 可达，按可达性本来就放行。
- 0 字节的未跟踪或忽略文件按空文件放行，扩展属性不看（任务 a13520b9）：数据区为空、内容只在 macOS 资源叉或 Linux user.* 属性里的文件会被当成空文件。不修：要做到跨平台得分平台读扩展属性，macOS 自带的 Python 列不出来，SELinux 主机上又每个文件都带 security.selinux；这类文件出现在工作树里要人为构造（2026-12-07，审查评级为记风险）。
- 归哪个守卫判对了、walk 读不出的写法，正常流程放行，只有看门狗到点时按超时拦（审查评级为记风险，底座同样）：同一行先定义再调用的 shell alias（`alias nuke='git branch -D'; nuke topic`）、本行用 `-c alias.<名>` 定义的 git 别名、值在本行不知道的命令词（`$G branch -D topic`，G 来自环境）。walk 不展开别名，也不猜环境里的值。
- 执行器交给 rm 的参数（§3.4）只认 rm 直接由 xargs 或 find 交出的情形。下面这些两版都漏，要人为构造，不修（任务 a13520b9 第三轮审查，记风险）：`parallel rm -rf {} ::: …` 的参数替换；外层管道经 `sh -c` 交给内层 xargs（`find .worktrees | sh -c 'xargs rm -rf'`）；xargs 或 `find -exec` 再经 `sh -c` 转交参数（`… | xargs sh -c 'rm -rf "$@"' _`）；命令替换先存进变量再喂给 xargs（`L=$(find .worktrees); echo "$L" | xargs rm -rf`）；xargs 用 here-string 或文件作输入（`xargs rm -rf <<< "$L"`、`xargs -a list rm -rf`）。`find -delete` 两版都不归 S4，另建任务 691f61b3 跟进。
- 用 `xargs -I` 把列出来的工作树填进路径（`find .worktrees -mindepth 1 -maxdepth 1 -print0 | xargs -0 -I@ rm -rf @/node_modules/.cache`）：交给 rm 的清单不运行读不出来，按判不出拦（第四轮审查记风险，不改）。要清的是工作树里的缓存，直接写路径（`rm -rf .worktrees/*/node_modules/.cache`）即可，按通配展开后逐个评估，实测放行。
- xargs 的白名单之外的选项一律按「读到的值交给了 rm」算（第五轮审查定：宁可多拦）：GNU 的 `-i`、`-l`、`-e` 在 macOS 上根本不认、`-n` 与 `-I` 同用的组合在真实命令里很少见，这类写法若喂的是别处的路径，会多拦一次；改成不带这些选项的写法即可。
- `coproc` 读成执行器（§3.5 表三）：`coproc ((…))` 的算术体按它自己的子 shell 的括号读，体内的行当子 shell 里的命令（多读，只会多拦），赋值不算到外层，紧凑、带空格与跨行三种写法都按外层原值评估（第五轮审查）。
- 单行写法 `coproc NAME { rm -rf .worktrees/x; }` 里花括号中的首条 rm 认不出（底座同样，第六轮审查记风险，不改）：`{` 不在命令开头，不读成花括号组，coproc 交出的命令是 NAME。写成独立一行的拆除，或不经 coproc，即照常判定。
- 同一条规则反方向只会多拦的两种，不改（同上）：xargs 的输入被重定向覆盖（`find .worktrees -print0 | xargs -0 rm -rf -- < list`，管道的输出其实没进 xargs）；管道之后才给变量赋值（`ls -d "$W"/* | xargs rm -rf; W=.worktrees`，喂 xargs 时 W 还不是这个值）。
- 把关键字本身从中间续行（`git worktr\` 换行 `ee remove wt`）：预扫去掉反斜杠后词不连续，不读；词法把续行读成空格，也拼不回关键字。底座同样漏，要人为构造，不修。
- 执行器表（§3.5 表三）之外的命令，参数一律是数据：`ssh host git …`、`grep "rm -rf" .` 里的 rm、git 不算命令。这是有意的放宽（相对旧版「任意位置都算」）。回放证据（21 天真实命令，S4 读的 1909 行、S5 读的 7854 行，2026-11-30）：
  - S4 一侧，表外命令的参数里写到 rm 或 git 的 111 次，参数像拆除的 54 次：远端执行 46 次（`ssh` 与远程测试脚本，在另一台机器上跑，与本机 worktree 无关），打印 2 次（`echo`），模式串 5 次（`grep`、`pgrep`、`sed`）。在本机执行参数里命令的只有 1 次：`trap 'rm -rf "$W"' EXIT`，据此把 `trap` 补进了表三。
  - S5 一侧 195 次，参数像拆除或提交的 9 次：远端 2 次，`python3 -c` 里当测试输入的字符串 7 次，没有一次是本机提交。
- 命令词是运行期值时（`$G branch -D x`，G 的值本行不知道），参数也当数据，同属放宽。回放里 S4 读的行有 727 个这样的命令（分布在 424 行），没有一个的参数像拆除；若按判不出拦，这 424 行（S4 读的行的 22%）都会被拦。值本行知道的，按表四拆词后照常读（2026-11-30 补上）。
- 交给 shell 执行、但命令行上看不见内容的脚本当外部程序（维护者 2026-11-30 裁定，§3.5 渠道清单最后一行），与上面两条同属一类放宽：运行期值的 `bash -c "$X"`、`eval "$X"`（含 `eval "$(ssh-agent -s)"`）、从管道或文件重定向喂给 shell 的标准输入、parallel 来自文件或标准输入的命令、嵌套超过 3 层的脚本、超过 8 层的命令替换、第 17 个执行器，都与 `./cleanup.sh` 一样只读看得见的部分，参数是数据，不改变位置，预扫与 walk 都不因它判不出。代价：藏在这类脚本里的拆除与提交不受保护，和藏在 cleanup.sh 里的一样。回放证据（21 天 177,568 条 Bash 命令，2026-11-30，与裁定前的版本比较）：
  - 两个守卫读的行 S4 12,747 → 12,743、S5 6,869 → 6,864，少读的 5 行只因含看不见内容的脚本才被读；
  - 原先拦、现在放 4 行，新增拦 0 行：`… | sh` 从管道读脚本 1 行、`timeout 60 bash -c "$CMD"`（CMD 在循环里赋值）1 行，归本条；`eval $P 2>&1 | grep …; …; eval $P` 这种写法 2 行，归下一条（P 不再被管道前段的 eval 置为不可信，第二次 eval 照读；只按本条也放行）。这 4 行在拆除守卫改造前都不拦；
  - 1964 条候选拆除命令 S4 18 → 18、计划逐条相同，S5 判不出 67 → 67；§3.5 两种读法样本在真实 bash、zsh 里跑（84 行），守卫比 shell 宽的 8 行全属本条（R17、R18、R31、R37）。
  - 「看得见」以表四展开后的结果为准（第四次复核）：值本行知道的 `bash -c "$CMD"`、`eval "$CMD"`、here-string 照读，预扫读到值未知的命令词算可能。同期全量回放：预扫多读 2 行（`eval $R` 的写法），两个守卫的判定与看到的提交逐行不变；真实 hook 与真实 bash、zsh 对照（§3.5 两种读法样本 50 条 × 2）放过而 shell 真的删了或提交了的仍是本条的那 8 行。
- 管道里在子 shell 跑的段、后台命令里的 eval、read、source 等改不了本 shell 的变量，之后变量照旧（同日裁定，§3.5 表一）；zsh 读法的管道最后一段在本 shell 跑，仍让变量不可信。管道、后台里显式赋值的变量仍按 §3.2 不可信（只会多拦）。
- IFS 只在本行写到它的地方改变（赋值、前缀赋值）；eval、source 在看不见的地方改 IFS 不在模型里（它们改别的变量时，那些变量一律遗忘）。
- `xargs`、不带 `:::` 的 `parallel` 自己读标准输入，交出去的命令拿不到 here-string 与 heredoc；守卫仍把它们当作那条命令的标准输入，只会多读到脚本。
- 执行器只认表三列出的选项。选项值里的命令（`env -S "…"`、`flock <锁> -c "…"`）当数据；`watch -x` 的参数照样拼成一行读（只会多看到命令）。
- zsh 的 `=( … )` 进程替换不读（bash 里是语法错误；21 天 177,568 条命令里没有一次真实使用）。
- 不加引号的 heredoc 或 here-string 交给 shell 时，其中的 `$( … )` 本行执行一次，展开后的正文交给那个 shell 再读时还会被当成脚本读一次（只会多读）。
- `$( … )` 的结尾按括号配对找，不认里面 `case` 分支的 `)`（`$(case x in a) …;; esac)` 会在 `a)` 处结束，余下的照常读）。
- zsh、ksh 的管道最后一段在本 shell 跑，其中的 cd 确实改变位置；按位置不确定读（表一），不按读法精确放行。

- D6/D7 确认通道（hook 返回 `ask`，只对评估完成、列得出清单的拦截开放）：待真人实测，实测步骤清单随任务 8fd94cd7 交付。
- D8：`rm` 的整行启发式不收窄（`X=$(mktemp …)` 不特判）。
- `while read`、`mktemp` 产生的目标仍判不出。
- `cd X && T=…; … $T` 中 `&&` 之后的赋值在链外不可信，按设计拦。
- 循环体里 `continue` 之后不可达的赋值也计入，HEAD 移动按整行算，这两处只会多拦。
- 执行目录要到运行时才确定、操作数又是绝对路径的 `git worktree remove`：在操作数自己的目录里列 worktree（它属于的那个仓库），不去猜运行时目录。

## 8. 回放基线

每批改动前后，用近 21 天真实会话记录里的拆除命令（约 2000 条候选、107 条历史拦截）在「git 永远答没有可丢的」的环境里重放，比较只由命令行本身决定的拦截。「原先拦、现在放」的每一条都要能归到一项已裁定的放宽，归不上的就是意外放宽。回放数据含本机私有路径，只在本机，不进仓库。依赖磁盘状态的放宽（D1–D4）无法重放，按历史拦截原文与静态计划估算。S5 除了比较判不出的提交，还逐行比较看到的提交数：拆词这类改动不改变判不出，只改变看到哪些提交，靠后者量化。预扫的改动（例如看不见内容的脚本跳过与否）会让守卫读到或不再读到一些行，这两份候选里看不到，另用同期全部 Bash 命令（约 17.8 万条）比较两个守卫各读哪些行，再对两边读到的每一行比较判定。
