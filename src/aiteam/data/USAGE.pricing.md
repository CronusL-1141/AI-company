# Codex API 等值价格目录使用说明

状态：开发候选。价格目录、独立 API/CLI 不依赖账号登录，不读取订阅凭据，不采集会话，不写 OS 数据库。已有的 Token 归因和 Claude 路径保持不变。

## 这次解决什么

计费工具内置旧表缺模型，不等于模型没有价格。本模块维护经过官方来源核验的完整目录，不依赖 ccusage 的缺价零值。随包提供当前 24 款模型、120 条模型/档位/长度费率和 10 个精确别名；具体来源与限制见 `src/aiteam/data/README.pricing.md`。运行中的 API 还会按需从 LiteLLM 公共价格表自动更新目录（见下文「自动更新」）。

目录金额是 USD/百万 Token，以十进制字符串保存；计算全程 Decimal。每条价格保留官方链接与实际核验时间，未知生效区间为 null，不把核验日当作历史价格生效日。每次报价都带目录版本与内容 SHA256；要复算相同口径，应保留当时目录文件并固定 `--catalog`。

Spark 官方仍未公布 API 美元价，不能借 GPT-5.3-Codex 或 Fast 价格代填。它是明确记录的例外，不是免费；已公布价格的模型必须补齐。

## 输入与结果

例子中的 Standard 是显式选定的估值口径；自动接入时应使用响应记录的实际服务档位，不能用请求想要的 Fast 代替服务实际返回的 Default。

```json
{"requests":[{"request_id":"example-1","model":"gpt-6-astra","service_tier":"standard","input_tokens":100,"cached_input_tokens":60,"cache_write_input_tokens":10,"output_tokens":20}]}
```

- `input_tokens` 包含缓存读取与缓存写入；普通输入 = 总输入 - 缓存读 - 缓存写，三部分互斥。
- 输出已含 reasoning 子集，不重复收费。整份会话累计输入不能当作单请求长度来选价格档。
- `service_tier` 必填；`default` 对应 Standard，`priority` 对应 Fast。缓存默认 0 只适用于调用方确认没有该类输入的请求，不能把未采集当作测得 0。
- 不接受重复 request_id、负数、浮点 Token、布尔 Token、缺少模型/档位或缓存总量超出输入；非法批次整体拒绝，不悄悄丢弃请求。
- 未覆盖模型/档位/输入区间保留在结果中。`request_count` 是全部合法提交请求的分母；`priced_request_count` 是已报价分子，不是账号采集覆盖率或 Token 覆盖率。
- 完整时 `total_usd` 是这批请求的 API 等值；不完整时总额为 null，`priced_subtotal_usd` 只表示已知小计。缺价不会缓存成永久零值。

## 使用

以下命令在已安装此候选包的环境使用；从源码测试可加 `PYTHONPATH=src`，将 `aiteam` 换成 `python3 -m aiteam.cli.app`。

```sh
aiteam pricing catalog
aiteam pricing validate --catalog verified-catalog.json
aiteam pricing quote --input requests.json --catalog verified-catalog.json
aiteam pricing supplement --catalog old-catalog.json --supplement verified-additions.json --version openai-new-revision
```

`supplement` 的输入使用同一完整目录契约，但 records 可以只包含本次已核验的补价项。按 `(model, tier, min_input_tokens, max_input_tokens)` 精确合并：同键更新、其他键保留；仍会拒绝区间重叠、旧核验时间回退、改写已有别名路由和把已有报价模型改成未价。改变价格区间分段或有官方依据的别名路由时应提供新的完整目录，不能用补价命令模糊覆盖。

这些命令只向 stdout 输出 JSON，不会覆盖原目录、安装配置或重启服务。`quote` 退出码 0=完整、2=缺价、1=输入/目录无效。补价后用相同 requests.json 指向新目录再算，即可看到被补齐的模型与新的版本摘要。

API：`GET /api/pricing/catalog` 返回有效目录与 SHA；`POST /api/pricing/quote` 接受上例并重新计算，不保存提交数据；`GET /api/pricing/auto-update` 返回两家现用目录、最近一次尝试及各自最近成功时间。尝试记录包含开始时刻、结果、错误码及涉及的型号或 HTTP 状态，另按原因统计跳过的型号数。账号详情（`GET /api/account-usage/{account_key}`）的 `price_catalog` 给出现在在用的目录（版本、来源、人工核对还是自动拉取、时间），每个估算的 `price_catalogs` 给出其中的请求各按哪份计价。客户端不能通过 API 指定服务端任意文件路径。目录错误返回 503，不回传路径或错误原始内容。

选用哪份目录（API 与命令行相同）：`--catalog` 显式路径 > `AITEAM_PRICING_CATALOG` > 数据目录里自动更新写下的目录（能读、校验通过、且核验时间不早于内置目录）> 包内目录。本机目录损坏或校验不过时改用包内目录并记一条警告，不返回 503；显式路径与环境变量指定的文件读不出时报错。

## 边界

账号用量页在价格说明区展示当前额度窗口用到的型号的核验提示。它按实际应用的费率记录计算：距离核验时间达到 30 天即提示久未核验；一个型号用到多条费率时取最早的核验时间，别名保留原型号并展示规范型号。目录顶层或未使用型号的近期核验不会刷新这条提示。自动更新找到同样的价格时会更新核对时间（见「自动更新」），之后的请求带新的时间，所以联网的机器通常只在下载一直失败，或用到只有人工价格、LiteLLM 没有的型号（如 codex-mini-latest）时看到这条提示。

缺价与核验年龄分开：未知型号或档位缺价照常标明；存在费率但核验时间缺失、非法、无时区或位于未来时，不宣称近期核验。严格目录校验仍拒绝非法或缺失日期。提示只覆盖本机看到的用量，不代表全账号，也不表示已观察到价格变化。

换目录（升级内置目录、自动更新写下新目录，或替换 `AITEAM_PRICING_CATALOG` 指向的文件）后，下一次报价就按新目录计价，用量页之后的新请求也按它计价。每次都重新读取目录文件，替换文件不需要重启 API（改这个环境变量本身要重启 API 才生效）。

套餐估算的每次请求按它发生时在用的目录计价一次，存下后不变：已有价格的型号调价后，之前的金额不动，之后的请求按新价。此前没有价格的型号，由之后第一份收录它的目录补算一次，再固定。用量本身从不改写。

这是“按指定价格版本估值”，不是实际支付、ChatGPT credits、订阅扣款或历史账单。GPT-5.5/5.4 的 full-session 计费语义、数据驻留、工具收费、税费与合同折扣均不能由逐请求 Token 自动还原。未完成账号绑定/同期周额度采样前，不提供全账号周费用外推。

Dashboard 账号展示消费独立结果，不能把金额塞回已有 Token 归因字段。账号额度的用户可选监控另见 [账号使用说明](USAGE.account-usage.md)，它不会自动确认请求归属或金额覆盖。

## 自动更新

打开用量概览读取金额，或打开账号用量页读取估算，都会检查是否该更新。价格一天最多核对一次：首次读取、或距上次尝试满 24 小时，API 在后台下载一次 [LiteLLM 公共价格表](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json)。缺价、某一家上次没核对成功或本机文件不可用时可以提前检查。两次尝试至少间隔 6 小时，失败也计入。离开页面后没有定时检查，命令行与报价接口也不触发下载。

- Codex 和 Claude 共用一次下载，分别校验和保存。两家都按型号、档位、输入区间逐档叠在内置目录上：价格相同的档保留内置所写、只更新核对时间，价格不同的档换成 LiteLLM 的费率并标为自动拉取，内置写的输入上限、生效起止、来源与备注保留。Claude 取 Anthropic 直连对话条目，区分标准和快速模式、缓存读取与两种写入时长。自动拉取的价格未经人工核对。
- 价格没变时不出新版本，只更新核对时间：Codex 目录保留版本号，重写拉取时间；Claude 不写新快照，核对时间取这次成功的时刻。套餐用量页的「所用价格表」不会因此每天多一条。
- 更新失败的原因记入日志。配置 `AITEAM_PRICING_CATALOG` 后两家均不自动下载。只读状态接口保留 Codex 的 `last_attempt` 和 `last_success_at`，Claude 对应 `claude_last_attempt` 和 `claude_last_success_at`。检查失败的一方继续使用上次可用的价格表。
- 本次读取照常返回已有金额。新价格从本机启用时起适用。过去没有可用价格的 Claude 型号取首份适用价格：仍在进行的会话在下次采集时补，已结束的由服务在新价格启用后自动补一次，30 天前结束或原件已删除的不补。其余情况可先用 `aiteam usage backfill` 预览，再运行 `aiteam usage backfill --apply`。能核实原件且整格没有金额时才补，部分已有金额的格保留旧小计。复制非默认数据库时同时保留同目录的 `pricing/claude/`。

设计与实测见 `docs/pricing-auto-maintenance-design.md`。

## 规则审查

Council ④ 有限审查记录：`5b696e2d-3103-4eea-9e7f-7492069c4aa9`。只为具名 Pricing 模型建立独立量纲契约，旧四量纲、旧页面以及未登记字段/重导出仍受拦截。没有修改 Claude 的指令、配置、Hook 或授信。
