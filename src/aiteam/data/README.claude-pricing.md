# Claude Code 单请求 API 等值计价

`claude_pricing.json` 是 Anthropic 第一方 Claude API 默认全球路由的公开价目快照。初始版本 `anthropic-2026-12-16` 覆盖 6 个型号、10 条现行费率和 1 条历史费率。价格单位为美元／百万 token。目录的 `in_use_from` 取首批现行价格核验中最后一条的时间，即 2026-12-16 15:53:44 UTC。每条记录的 `verified_at` 表示实际核验时刻，费率变更的边界由 `effective_from` 记录。这里估算模型 token 金额，不含工具单独收费、区域加价、合同折扣或订阅额度。

## 逐条核验

下表的标准价取自对应型号页的 Pricing 栏，列中保留原文中的单价。核验日期为 2026-12-16，时间列为 UTC。每行还与 [Anthropic 定价总表](https://platform.claude.com/docs/en/about-claude/pricing#model-pricing) 交叉核对。

| 型号与来源 | 条件 | Input | Output | 5m cache write | 1h cache write | Cache read | 核验时间 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| [claude-fable-5-1](https://platform.claude.com/docs/en/models/fable-5-1/overview) | 标准 | $10 | $50 | $12.50 | $20 | $0.25 | 15:53:44 |
| [claude-fable-5-2](https://platform.claude.com/docs/en/models/fable-5-2/overview) | 标准 | $8 | $40 | $10 | $16 | $0.20 | 15:53:31 |
| [claude-haiku-5-5](https://platform.claude.com/docs/en/models/haiku-5-5/overview) | 输入 ≤ 100,000 | $0.10 | $0.50 | $0.125 | $0.20 | $0.01 | 15:53:31 |
| [claude-haiku-5-5](https://platform.claude.com/docs/en/models/haiku-5-5/overview) | 输入 > 100,000 | $0.50 | $2.50 | $0.625 | $1 | $0.05 | 15:53:31 |
| [claude-opus-5](https://platform.claude.com/docs/en/models/opus-5/overview) | 标准 | $5 | $25 | $6.25 | $10 | $0.50 | 15:53:44 |
| [claude-opus-5-5](https://platform.claude.com/docs/en/models/opus-5-5/overview) | 标准 | $4 | $20 | $5 | $8 | $0.20 | 15:53:44 |
| [claude-sonnet-5-5](https://platform.claude.com/docs/en/models/sonnet-5-5/overview) | 标准 | $2 | $10 | $2.50 | $4 | $0.10 | 15:53:31 |

快速模式的输入、输出两列摘自 [Fast mode pricing](https://platform.claude.com/docs/en/about-claude/pricing#fast-mode-pricing)。其余三列按官方规则计算，依据是 “Prompt caching multipliers apply on top of fast mode pricing.” [缓存定价](https://platform.claude.com/docs/en/about-claude/pricing#prompt-caching)规定，5 分钟和 1 小时写入分别按该档输入价的 1.25 倍和 2 倍，读取乘数按型号选择。

| 型号与来源 | Input | Output | 5 分钟写 | 1 小时写 | 读 | 读乘数 | 核验时间 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [claude-fable-5-2](https://platform.claude.com/docs/en/build-with-claude/fast-mode#pricing) | $16 | $80 | $20 | $32 | $0.40 | 0.025 | 15:53:44 |
| [claude-opus-5](https://platform.claude.com/docs/en/build-with-claude/fast-mode#pricing) | $10 | $50 | $12.50 | $20 | $1 | 0.1 | 15:53:44 |
| [claude-opus-5-5](https://platform.claude.com/docs/en/build-with-claude/fast-mode#pricing) | $8 | $40 | $10 | $16 | $0.40 | 0.05 | 15:53:44 |

Opus 5 的快速模式属于研究预览。按 [Fast mode 的响应说明](https://platform.claude.com/docs/en/build-with-claude/fast-mode#checking-which-speed-was-used)读取实际的 `usage.speed`。服务级别 `usage.service_tier` 不能代替速度，也不沿用 Codex 的 `priority` 映射。

## 历史费率

Anthropic 在 2026-10-07 将 Sonnet 5.5 的缓存读取价从每百万 token 0.20 美元降至 0.10 美元，其余价格保持原值。公告只给日期，本项目约定于当天 00:00 UTC（美西 10 月 6 日 17:00）切换。更早的请求用首份可考价格折算。旧价核验时间为 2026-12-16 18:20:46 UTC，两条费率都保留在价目文件中。 [10 月 7 日平台发布说明](https://platform.claude.com/docs/en/release-notes/overview#october-7-2026) · [Haiku 5.5 公告](https://www.anthropic.com/claude-haiku-5-5#further-updates)

其余型号的标准与快速模式均对照了首发资料。可逐项对照的首发单价与现行费率一致，沿用已核验的公开费率折算。 [Opus 5](https://www.anthropic.com/news/claude-opus-5) · [Opus 5.5](https://www.anthropic.com/claude-opus-5-5) · [Fable 5.1](https://platform.claude.com/docs/en/release-notes/overview#september-1-2026) · [Fable 5.2 标准及快速](https://platform.claude.com/docs/en/release-notes/overview#november-9-2026) · [Haiku 5.5](https://www.anthropic.com/claude-haiku-5-5#pricing)

解析原件时，只有带 `requestId` 的请求可计价。缺少该编号的流式更新无法可靠去重，仍按旧规则逐行累计用量，金额留空。网关转发的 Claude 请求与直接调用使用相同的官方价目。

## 调用

对一份明确提供的目录，调用 `quote_request` 逐请求报价。`bucket_epoch` 在这个单目录接口里用于选择历史费率，省略则取该目录最后一期。四层计数来自 `message.usage`，两种写入时长来自 `usage.cache_creation`。实际采集使用下文的多期价目，保留请求首次有效时间，不把整刻钟当成同一价格期。

```python
from aiteam.services.claude_pricing import bundled_catalog, quote_request
from aiteam.types import PricingClaudeRequest

catalog = bundled_catalog()
request = PricingClaudeRequest(
    model="claude-opus-5-5", speed="standard", service_tier="standard",
    input_tokens=3, output_tokens=7, cache_read_input_tokens=11,
    cache_creation_input_tokens=30, ephemeral_5m_input_tokens=13, ephemeral_1h_input_tokens=17,
)
quote = quote_request(request, catalog)
assert quote.amount_pico_usd == 355_200_000
```

- [完整输入](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)为普通输入加缓存读取和写入总量。三部分互斥。写入总量用于核对明细和判档，计费时只计两种时长各自的 token。写入总量明确为零时可省略明细。
- [Haiku 5.5 长输入规则](https://platform.claude.com/docs/en/about-claude/pricing#long-context-pricing)包括 “including cache reads and cache writes”。按单次完整输入选档，输出不参与判档。超过 100,000 后，普通输入、两类写入、读取和输出都用高档费率。不能先把多次请求合并再选档。
- 有价时 `amount_pico_usd` 为整数，每单位为 10⁻¹² 美元，`rate_record` 给出所用费率。缺价时两者为空，`reason` 区分未知型号、服务级别、速度、区间或缓存明细问题。计数必须为非负整数。价格用十进制字符串，每 token 须能精确表示为整数个 10⁻¹² 美元。
- [官方型号和别名](https://platform.claude.com/docs/en/models/overview)列出 `claude-opus-5-5`。[命名规则](https://platform.claude.com/docs/en/about-claude/models/model-ids-and-versions)为 `claude-{name}-{major}[-{minor}]`。截至 2026-12-16 15:57:58 UTC，未找到 `claude-opus-5.5` 的官方别名或独立价格，返回 `model_id_unverified`。不猜测后缀或替换标点。

## 维护

### 随包记录

随包表保存首份可考价、核验来源及已核实的历史变动。更新随包资料时保留首份目录的版本、起用时刻和历史记录，按型号和速度写齐当期已核验的输入区间。逐条核实价格来源、长输入门槛、快速模式与缓存乘数，更新实际查证行的核验时间、上表和对应测试。新费率记录注明 `effective_from`。不改写过去的费率。自动更新不会写入本文件或 `claude_pricing.json`。

### 按需更新

账号页和用量概览页读金额时共用一次 [LiteLLM 公开表](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json) 下载。首次读取或距上次尝试满一天可更新，缺价等情形最早 6 小时重试。若部署者已指定 `AITEAM_PRICING_CATALOG`，两家均不自动下载。下载内容未逐条人工核对，型号、区间、十倍变价和费率大小关系都按两家各自的规则验证，各自记录成功或失败。

- 取没有路径前缀的 `litellm_provider=anthropic`、`mode=chat` 条目，日期版和无日期版分别收录。按型号、速度覆盖随包现行档，保留未列的型号、速度和 Sonnet 旧档。
- 普通输入、输出、5 分钟写入、1 小时写入和缓存读取分别取 `input_cost_per_token`、`output_cost_per_token`、`cache_creation_input_token_cost`、`cache_creation_input_token_cost_above_1hr`、`cache_read_input_token_cost`。按十进制精确换算。缺缓存费率时只有实际用到这一层的请求缺价。输入、输出缺失或非法时该方目录未通过结构检查，保留原目录。
- 超过 100,000 的长档按键名追加 `_above_100k_tokens`，包括 `cache_creation_input_token_cost_above_1hr_above_100k_tokens`。快速模式按 `provider_specific_entry.fast` 乘全部五项，忽略地区加价 `us`。不从其他型号、短档或标准价推测缺失费率。
- 费率、覆盖范围发生变化或最新快照损坏后重新取得有效表时，在实际数据库所在目录下保存 `pricing/claude/<UTC启用时刻>_<SHA-256>.json`。更新不替换旧快照。下载和核对在后台，计价和回放无需网络。CLI 指向另一份数据库时，从目标数据库所在目录下的 `pricing/claude/` 读快照，迁移时要一并复制。

### 请求按哪期计价

同一 `requestId` 的首条有效时间确定价格期，后续流式快照只更新用量和实际速度等明细。先用当时生效的目录，报不出价时才向后找第一份能计价的目录。早于本机首份记录的请求从随包表开始查，仍遵守 Sonnet 历史分界。

升级后，随包目录按最新核验日的 UTC 零点重新生效，覆盖更早下载的快照中同型号的价格。随包表缺少的型号继续用当时最近快照里的记录。同日稍后下载的新快照优先。选价不写文件，十倍检查也按同一规则选取比较基准。

主会话、成员、后台重测和手工补算共用这套规则。新型号的价格在会话结束后才到时，服务自动补上金额。其余缺价可以用 `aiteam usage backfill` 预览，确认后运行 `aiteam usage backfill --apply`。拉取本身不扫描原始会话。

用量没变时，不覆盖已有金额。部分已计价的格只存小计，不能逐条证明新增部分，因此保留原小计。整格没有金额且用量可核实的，才可补价。新用量到来时按每个请求的历史适用价重算该格，因此升级时仍在增长的格可能用到新版随包价格。若历史文件读不出或摘要不符，受影响的格继续记用量并保留已有金额。手动移走文件会丢失价格期的起点。详见 `docs/pricing-auto-maintenance-design.md` 与 `docs/usage-overview-design.md` 第 4.4 节。
