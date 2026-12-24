# OpenAI API 费率目录

本目录是截至 **2026-09-14 04:55:51 UTC** 核验的 OpenAI 官方公开 API 费率快照；**2026-10-12 06:50 UTC** 补入 gpt-6.1-sol，只核验了该模型的 8 条记录，其余记录仍是 09-14 的核验结果（各记录自带 `verified_at`）。
**2026-10-22** 新增 GPT-6 Astra 与 GPT-6.1 Sol 的 4 条 Ultrafast 短/长上下文记录，同时逐项重核这两款模型既有 Standard/Fast/Flex/Batch 短长费率，与当前官方表一致，更新其核验时间；其他模型核验时间保持原值。
**2026-12-09** 新增 GPT-6.2 Astra 与 GPT-6.2 Sol 的 16 条记录（Standard/Fast/Ultrafast/Batch 各分短、长上下文），核验时间 2026-12-09 08:22:22 UTC。数字取自官方定价表的 Markdown 版（页面地址加 `.md`），再与两款模型页的倍率说明、定价页 HTML 中的数字交叉核对；与两款模型上线当天（2026-11-17）的官方页面存档逐行比对，价格自上线以来未变。用 `aiteam pricing supplement` 合入，其他记录及其核验时间不变。
**2026-12-09 11:48:06 UTC** 把 GPT-5.6 Sol 的 8 条记录（Standard/Fast/Flex/Batch 各分短、长上下文）从优惠价改为原价（list 价）：官方优惠已于 2026-11-30 结束，2026-12-01 起恢复原价。8 条逐条对照官方定价表的 Markdown 版，核验时间即该次读取的时刻；Standard 短上下文四项与长上下文倍率（输入 2 倍、输出 1.5 倍）另与该模型页（11:59:41 UTC 读取）核对一致。用 `aiteam pricing supplement` 合入，其他记录及其核验时间不变。目录按更新时间计价：换目录前已存的采样保留当时的价格，不重算（维护者 2026-12-09 裁定，任务 79ba5f70）。
**2026-12-12** 新增 GPT-6.3 Astra 的 6 条记录（Standard/Fast/Batch 各分短、长上下文），核验时间 2026-12-12 19:32 UTC（读取工具不回时刻，取读取结束时的分钟）。数字取自官方定价表的 Markdown 版，与该模型页的单价（8 / 0.40 / 10 / 40）和倍率说明（Fast 为同上下文长度 Standard 的 2 倍、Batch 为 Standard 的一半、超过 272000 输入整次按长上下文计）逐条核对一致。官方不为它提供 Ultrafast 与 Flex。用 `aiteam pricing supplement` 合入，其他记录及其核验时间不变。
**2026-12-24** 发版前按 LiteLLM 公共价格表核对：既有价格都没有变；给 6 个旧的 Codex 型号（gpt-5-codex、gpt-5.1-codex、gpt-5.1-codex-max、gpt-5.1-codex-mini、gpt-5.2-codex、gpt-5.3-codex）各补一条 Batch 记录，是各自 Standard 的一半。这 6 条取自 LiteLLM，未经人工核对，备注里已标明。
`openai_pricing.json` 的版本为 `litellm-2026-12-24-cefe52fb`，涵盖 24 个有公开费率的模型、120 条模型/档位/输入区间记录、10 个有官方依据的精确别名，以及 1 个明确未价模型。

本文件说明的是随包发布的内置目录。运行中的 OS 还会按需从 LiteLLM 公共价格表自动更新，一天最多核对一次：以本目录为底，按型号、档位、输入区间逐档叠上 LiteLLM 的价格，结果写进 OS 数据目录，不改本文件；价格相同的档保留本目录所写，只更新核对时间，价格不同的档换成 LiteLLM 的费率，本目录写的输入上限、生效起止、来源与备注保留；LiteLLM 没列的人工记录保留原核验时间；自动更新的价格只经三道检查，未经人工核对。发版前用 `scripts/refresh_bundled_pricing.py` 按同一规则核对本目录自有的型号，新型号不随它进本目录。规则见 `docs/pricing-auto-maintenance-design.md`。

## 金额口径

所有单价均为 **USD / 1,000,000 tokens**，以十进制字符串保存。它们用于按选定目录估算模型 token 成本，不是实际账单，也不表示 ChatGPT 订阅额度、credits、API 实付或历史某日价格。

- `input` 是普通未缓存输入的单价；`cached_input` 是缓存读取单价；`cache_write` 是缓存写入单价；`output` 是输出单价。
- 输入 token 总量包含缓存读取及写入。普通输入量应为 `input_tokens - cached_tokens - cache_write_tokens`。三种输入费率互斥；缓存写入费率不是附加费。见[官方缓存计价公式](https://developers.openai.com/api/docs/guides/prompt-caching#monitor-cache-performance)。
- GPT-5.6 及之后的模型有单独写缓存费率。GPT-5.5 及更早模型的官方规则为没有额外写入收费，因此这些记录将 `cache_write` 设为与普通 `input` 相同的单价，并在 `notes` 说明；不以零值表示。见[官方模型缓存差异](https://developers.openai.com/api/docs/guides/prompt-caching#summary-of-model-differences)。
- `null` 表示未知或未提供该项价格，不等于零。目录中每条记录的四类费率均有来源依据，未价模型单独列入 `unpriced_models`。
- 未知模型、未公开服务档位、超出目录输入区间、缺少计价所需 token 分类，不能由最近似模型或固定倍率补全。
- 未计入工具调用、文件/容器存储、区域数据驻留加价、税费、合同折扣、credits 或其它独立账单项目。官网所述适用模型区域处理加价为 10%，本目录保留普通 API 基础费率。

## 输入区间与服务档位

`min_input_tokens` 和 `max_input_tokens` 均为闭区间边界。短上下文为 0 至 272000，长上下文从 272001 开始；有长上下文价的请求整次采用匹配记录，不按越过阈值的部分累进计算。

GPT-6 Astra、GPT-6.1 Sol、GPT-6.2 Astra/Sol、GPT-6.3 Astra 与 GPT-5.6 模型页明确最大输入为 922000。GPT-5.3-Codex、GPT-5.2-Codex、GPT-5-Codex、GPT-5/mini/nano、GPT-5.4-mini/nano 页明确最大输入为 272000。其它模型页仅给上下文窗口时，目录以上下文窗口作为报价覆盖界，并在记录中注明这不是 API 最大可用输入承诺；未自行扣减最大输出量。

GPT-5.5 与 GPT-5.4 官方将 Standard/Batch/Flex 的长上下文倍率描述为 **full session**。本目录保留其公布的短/长费率，只用于当前所选 rate card 的估值；逐条使用量结果不能声称重建了 session 的最终账单。两款模型没有公开 Fast 长上下文价，故不存在该组合的记录。

API `fast` 与 `priority` 是同一服务档位的名称；实际计价应采用响应返回的档位。请求可能降级并返回 `default`，此时适用 Standard。目录采用规范值 `standard/fast/ultrafast/flex/batch`。Ultrafast 收录 GPT-6 Astra、GPT-6.1 Sol 与 GPT-6.2 Astra/Sol 官方逐项单价（GPT-6.2 为推广价，见「时间与维护」）；GPT-6.3 Astra 官方不支持 Ultrafast，目录里没有它的 Ultrafast 记录；未知档位保留原值并返回未计价，不套用其它档位。见[Fast mode 文档](https://developers.openai.com/api/docs/guides/fast-mode)。

官方不为新模型提供 Flex，GPT-6.2 Astra/Sol 与 GPT-6.3 Astra 因此没有 Flex 记录，这类请求报告为 `service_tier_not_in_catalog`。目录目前无法区分「官方不提供该档位」与「价格未知」，两者都按未计价处理。

GPT-5.6、GPT-6 Astra、GPT-6.1 Sol、GPT-6.2 Astra/Sol 与 GPT-6.3 Astra 的 API Fast 单价是 Standard 的 2 倍；ChatGPT credits 的倍率不同，不能混用。见[Codex 速度与 API 口径说明](https://learn.chatgpt.com/docs/agent-configuration/speed)。
GPT-6 Astra Fast 不适用于 EU 数据驻留，GPT-6.2 Ultrafast 只支持 US 数据驻留；本目录中存在费率不表示当前账户或地域具备使用资格。

## 来源与模型覆盖

当前和普通历史模型的多档位费率来自[官方 API 定价表](https://developers.openai.com/api/docs/pricing)。
下表的单价顺序为普通输入 / 缓存读取 / 缓存写入 / 输出，均为 Standard 短上下文 USD/百万 tokens。
各模型链接同时支持模型标识、快照及输入边界的核验。历史专用 Codex 模型的 Standard 价以各自模型页为来源；GPT-5.3-Codex Fast 价来自主定价表。

| 模型及官方模型页 | Standard 短上下文单价 | 已列服务档位 |
| --- | --- | --- |
| [gpt-6.3-astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra) | 8.00 / 0.40 / 10.00 / 40.00 | standard / fast / batch |
| [gpt-6.2-astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra) | 8.00 / 0.40 / 10.00 / 40.00 | standard / fast / ultrafast / batch |
| [gpt-6.2-sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) | 2.00 / 0.10 / 2.50 / 10.00 | standard / fast / ultrafast / batch |
| [gpt-6-astra](https://developers.openai.com/api/docs/models/gpt-6-astra) | 10.00 / 1.00 / 12.50 / 50.00 | standard / fast / ultrafast / flex / batch |
| [gpt-6.1-sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol) | 2.00 / 0.10 / 2.50 / 10.00 | standard / fast / ultrafast / flex / batch |
| [gpt-5.6-sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) | 5.00 / 0.50 / 6.25 / 30.00 | standard / fast / flex / batch |
| [gpt-5.6-terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) | 2.00 / 0.20 / 2.50 / 12.00 | standard / fast / flex / batch |
| [gpt-5.6-luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) | 0.20 / 0.02 / 0.25 / 1.20 | standard / fast / flex / batch |
| [gpt-5.5](https://developers.openai.com/api/docs/models/gpt-5.5) | 5.00 / 0.50 / 5.00 / 30.00 | standard / fast / flex / batch |
| [gpt-5.4](https://developers.openai.com/api/docs/models/gpt-5.4) | 2.50 / 0.25 / 2.50 / 15.00 | standard / fast / flex / batch |
| [gpt-5.4-mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini) | 0.75 / 0.075 / 0.75 / 4.50 | standard / fast / flex / batch |
| [gpt-5.4-nano](https://developers.openai.com/api/docs/models/gpt-5.4-nano) | 0.20 / 0.02 / 0.20 / 1.25 | standard / flex / batch |
| [gpt-5.2](https://developers.openai.com/api/docs/models/gpt-5.2) | 1.75 / 0.175 / 1.75 / 14.00 | standard / fast / flex / batch |
| [gpt-5.1](https://developers.openai.com/api/docs/models/gpt-5.1) | 1.25 / 0.125 / 1.25 / 10.00 | standard / fast / flex / batch |
| [gpt-5](https://developers.openai.com/api/docs/models/gpt-5) | 1.25 / 0.125 / 1.25 / 10.00 | standard / fast / flex / batch |
| [gpt-5-mini](https://developers.openai.com/api/docs/models/gpt-5-mini) | 0.25 / 0.025 / 0.25 / 2.00 | standard / fast / flex / batch |
| [gpt-5-nano](https://developers.openai.com/api/docs/models/gpt-5-nano) | 0.05 / 0.005 / 0.05 / 0.40 | standard / flex / batch |
| [gpt-5.3-codex](https://developers.openai.com/api/docs/models/gpt-5.3-codex) | 1.75 / 0.175 / 1.75 / 14 | standard / fast |
| [gpt-5.2-codex](https://developers.openai.com/api/docs/models/gpt-5.2-codex) | 1.75 / 0.175 / 1.75 / 14 | standard |
| [gpt-5.1-codex-max](https://developers.openai.com/api/docs/models/gpt-5.1-codex-max) | 1.25 / 0.125 / 1.25 / 10 | standard |
| [gpt-5.1-codex](https://developers.openai.com/api/docs/models/gpt-5.1-codex) | 1.25 / 0.125 / 1.25 / 10 | standard |
| [gpt-5.1-codex-mini](https://developers.openai.com/api/docs/models/gpt-5.1-codex-mini) | 0.25 / 0.025 / 0.25 / 2 | standard |
| [gpt-5-codex](https://developers.openai.com/api/docs/models/gpt-5-codex) | 1.25 / 0.125 / 1.25 / 10 | standard |
| [codex-mini-latest](https://developers.openai.com/api/docs/models/codex-mini-latest) | 1.5 / 0.375 / 1.5 / 6 | standard |

GPT-5.4 Batch/Flex 短上下文 `cached_input` 保留官网显示的 `0.13`，未改为推算的 `0.125`。

`gpt-5.6` 路由至 Sol 的别名关系来自 [Sol 模型页](https://developers.openai.com/api/docs/models/gpt-5.6-sol)。
另外 9 个日期快照别名只采用对应模型页列出的精确字符串；不以任意前缀、日期后缀或模糊模型名匹配费率。

## 未公开价格

`gpt-5.3-codex-spark` 的[官方 Codex token 费率表](https://learn.chatgpt.com/docs/pricing#token-rates)仅标为研究预览，没有 API USD 单价。
[官方速度页](https://learn.chatgpt.com/docs/agent-configuration/speed#codex-spark)说明其是独立模型、使用独立限制，并面向 Pro 研究预览。
故目录将它列为未价，不能套用 GPT-5.3-Codex、快速模式或其它模型价格，更不能按免费处理。

## 时间与维护

`verified_at` 是实际核验公开页面的 UTC 时刻，顶层和每条记录都保留该字段。它既不是模型发布日期，也不是价格生效日期。
除下面 4 条外，来源没有确立价格的完整生效区间，记录的 `effective_from/effective_until` 均为 `null`。
当前价格快照不能自动用于断言过去某次运行当时应付的价格。

GPT-6.2 Astra/Sol 的 4 条 Ultrafast 记录收的是推广价（Standard 的 3 倍），`effective_until` 为 2027-02-28 太平洋时间当天结束；官方没有给出推广起点，`effective_from` 为 `null`。2027-03-01（太平洋时间）起官方改收 6 倍的 list 价。schema v1 同一模型、档位、输入区间只能有一条记录，报价也不按 `effective_until` 切换，所以 list 价没有收录：LiteLLM 改收 list 价后的下一次自动更新即跟进。内置目录仍要在 2027-03-01 之前发布含 list 价的新版本，否则只用内置目录的离线机器还会按推广价估算，偏低一半。指定价目文件的部署者应同步更新该文件。


新增或更新内置目录时应逐条核对主定价表、模型页、缓存和服务档位规则，保留原记录的核验时间；新的核验时间只标记实际重查过的记录。这条人工核对只适用于内置目录，不适用于自动更新。
保留已验证十进制价格、明确来源与区间，不根据模型名猜价；未知组合明确报告未覆盖。
读取内置目录不需要联网或额外依赖。

## 套餐模式元数据

`speed_modes` 保存官方同模型 Standard 基线的包含额度与购买 credits 倍率。Fast 分别为 2.5 / 2，GPT-6 Astra 与 GPT-6.1 Sol Ultrafast 分别为 8 / 6。GPT-6.2 的倍率不同（Fast 2 / 2；Ultrafast 包含额度 6，credits 推广期 3、之后 6），而每个档位只能有一条 `speed_modes`，本版没有收录 GPT-6.2 与 GPT-6.3 Astra 的倍率。此字段仅供规则说明，不参与 API 报价、真实 token 或已观测 `used_percent` 的计算。套餐预测继续按去重后的 API 等值金额除以实测额度增量校准，不二次乘倍率。旧目录可省略此字段，空列表不改变其原有摘要。

Ultrafast 记录与 GPT-6.2、GPT-6.3 Astra 全部记录的 `cache_write` 为官方 30m 写入价格；12h 价格更高（GPT-6.2 与 GPT-6.3 Astra 为同档普通输入的 2.5 倍），现有用量契约没有缓存时长证据，不能宣称覆盖所有缓存保持方式。
