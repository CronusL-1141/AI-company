# Codex API 等值价格目录使用说明

状态：开发候选。价格目录、独立 API/CLI 不依赖账号登录，不读取订阅凭据，不采集会话，不写 OS 数据库。已有 Token 归因页面和 Claude 路径保持不变。

## 这次解决什么

计费工具内置旧表缺模型，不等于模型没有价格。本模块维护经过官方来源核验的完整目录，不依赖 ccusage 的缺价零值。随包提供当前 23 款模型、108 条模型/档位/长度费率和 10 个精确别名；具体来源与限制见 `src/aiteam/data/README.pricing.md`。运行中的 API 还会按需从 LiteLLM 公共价格表自动更新目录（见下文「自动更新」）。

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

API：`GET /api/pricing/catalog` 返回有效目录与 SHA；`POST /api/pricing/quote` 接受上例并重新计算，不保存提交数据；`GET /api/pricing/auto-update` 返回自动更新的开关与最近一次尝试（开始时刻、结果、错误码及其点名的型号或 HTTP 状态、按原因计数的被跳过型号），`PUT /api/pricing/auto-update` 只收 `{"enabled": true|false}`，关掉时一并停下正在进行的更新。账号详情（`GET /api/account-usage/{account_key}`）的 `price_catalog` 给出这次读取实际用的目录（版本、来源、人工核对还是自动拉取、时间）。客户端不能通过 API 指定服务端任意文件路径。目录错误返回 503，不回传路径或错误原始内容。

选用哪份目录（API、命令行与采样相同）：`--catalog` 显式路径 > `AITEAM_PRICING_CATALOG` > 数据目录里自动更新写下的目录（能读、校验通过、且核验时间不早于内置目录）> 包内目录。本机目录损坏或校验不过时改用包内目录并记一条警告，不返回 503；显式路径与环境变量指定的文件读不出时报错。

## 边界

账号用量页在价格说明区展示最新本机采样涉及型号的核验提示。它使用该次采样实际应用的费率记录，按读取页面时的 UTC 时间计算：距离核验时间达到 30 天即提示久未核验；多个实际应用费率取最早核验时间，精确别名保留原型号并展示规范型号。目录顶层或未使用型号的近期核验不会刷新这条提示。

缺价与核验年龄分开：未知型号或档位缺价照常标明；存在费率但核验时间缺失、非法、无时区或位于未来时，不宣称近期核验。严格目录校验仍拒绝非法或缺失日期，未来日期的提示为无可用核验时间。空采样不产生“近期核验”的结论。提示仅覆盖最新本机采样，不代表整个周期或全账号；不更改采样金额、估算算法、价格表或核验日期，也不表示已观察到价格变化。

换目录（升级内置目录、自动更新写下新目录，或替换 `AITEAM_PRICING_CATALOG` 指向的文件）后，之后的采样按新目录计价。每轮采样、每次报价和每次打开用量页都重新读取目录文件，替换文件不需要重启 API（改这个环境变量本身要重启 API 才生效）。已保存的采样不重新计价，采样时算出的金额不变。

当前额度周期里，有些请求在采样时没有算出金额（目录当时没有这个模型、档位或长度区间）。打开用量页时，这些请求按当前价格表补算金额，计入周期金额；「暂无价格表」提示和请求数改按仍算不出的请求显示。补算有几条边界：
- 补算部分跟着当前价格表走：周期内价格表再更新，这部分按新价重算。采样时已算出的金额不变。
- 只算当前周期。按 Spark 单独计量的请求不计入。
- 补算算不出来时（例如机器很忙），页面照常按采样时的金额显示，下次打开再算。
- 接口在估算里写明补算的请求数、金额和所用价格表的版本。

这是“按指定价格版本估值”，不是实际支付、ChatGPT credits、订阅扣款或历史账单。GPT-5.5/5.4 的 full-session 计费语义、数据驻留、工具收费、税费与合同折扣均不能由逐请求 Token 自动还原。未完成账号绑定/同期周额度采样前，不提供全账号周费用外推。

Dashboard 账号展示消费独立结果，不能把金额塞回已有 Token 归因字段。账号额度的用户可选监控另见 [账号使用说明](USAGE.account-usage.md)，它不会自动确认请求归属或金额覆盖。

## 自动更新

API 在需要时从 LiteLLM 公共价格表（BerriAI/litellm 仓库的 `model_prices_and_context_window.json`）自动更新目录，没有定时器：
- 触发：账号用量页读估算时，补算之后仍有型号或档位报不出价（目录明确列为未定价的不算），或在用目录满 30 天，或本机目录文件不可用。每 6 小时最多尝试一次，失败也算；配置了 `AITEAM_PRICING_CATALOG` 或在用量页关掉开关时不拉取。
- 不阻塞：触发它的那次读取照常用原目录返回，下载、解析与检查在一次性子进程里做；之后的读取用新目录，当前周期里样本没算出价的请求随之补算。
- 用法：只取 OpenAI 直连的对话条目，按型号覆盖内置目录（LiteLLM 没有的型号保留内置记录），别名、未定价型号与套餐倍率仍取内置。
- 检查：结构、任一费率与在用目录相比涨跌不超过 10 倍、每条记录 输出 ≥ 输入 ≥ 缓存读取；任一不过就整份丢弃，继续用原目录，用量页显示原因。
- 自动更新的价格未经人工核对，用量页的状态行会标明来源。内置目录的补价仍先核验，目录独立版本化。命令行与报价接口不联网。

设计与实测见 `docs/pricing-auto-maintenance-design.md`。

## 规则审查

Council ④ 有限审查记录：`5b696e2d-3103-4eea-9e7f-7492069c4aa9`。只为具名 Pricing 模型建立独立量纲契约，旧四量纲、旧页面以及未登记字段/重导出仍受拦截。没有修改 Claude 的指令、配置、Hook 或授信。
