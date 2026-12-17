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

一次加载目录，逐请求传入 `quote_request`。历史报价提供代表请求首次有时间记录的 `bucket_epoch`，单位为 UTC epoch 秒。省略时间时用当前目录最后一期费率。离线重测用 `claude_tariff.amount_pico_usd` 接收原始桶键和计数，选择和计算共用同一规则。保留 `message.model` 的原始拼写。四层计数直接来自 `message.usage`，其中写入的两项时长来自 `usage.cache_creation`，传参时将这两项展开。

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

Claude 目录独立于 OpenAI 目录，价格计算无需联网、读取账号或访问数据库。价格变更时保留历史费率及来源，新增带 `effective_from` 的费率记录。同一型号和速度的一期记录应写齐全部已核验的输入档。选择当期后，档位缺失的请求留为空价。逐条复核来源、长输入门槛、快速模式及缓存乘数，更新实际重查行的时间、上表和对应测试。保留首份目录的版本和 `in_use_from` 供说明层引用。
