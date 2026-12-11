---
created: 2026-06-03
updated: 2026-11-03
---

# 供应商

## 目标

将 OpenAI 格式的请求翻译为不同 LLM 供应商的原生 API 格式，屏蔽上游差异，对客户端暴露统一的接口。

## 预期行为

### reasoning_effort 归一化

1. 请求入口（`sag-router/src/routes.rs`）在 dispatch 前对 `reasoning_effort` 做归一化：`trim()` + `to_ascii_lowercase()`
2. 空字符串（`""` 或纯空白）归一化为 `None`
3. 未知值不拒绝，仅小写化后透传（网关设计原则：拒绝未知值是反模式）

### 请求翻译

1. 客户端发送 OpenAI 兼容请求（JSON body）
2. `reasoning_effort` 在入口处归一化（见上节）
3. 根据 `provider_type` 选择适配器
4. 适配器将请求翻译为上游格式：
   - **OpenAI**：透传（本身就是 OpenAI 格式）
   - **Anthropic**：提取 system messages → 合并为 `system` 参数，翻译 content blocks、stop_sequences、tool_choice；**将 `reasoning_effort` 翻译为 `thinking: {type: "enabled", budget_tokens: N}`**（见「Anthropic Extended Thinking 翻译」节）
5. 发送请求到上游（认证根据供应商类型：OpenAI → `Authorization: Bearer`，Anthropic → `x-api-key`）
6. 收到响应后翻译回 OpenAI 格式

### 工具定义跨 codec 保真

工具定义在 IR 中以 `IrTool` 承载，`raw` 保留协议特有的工具字段。三条 codec（chat / Responses / Anthropic）共享同一套读写约定：

1. **两种布局**：chat 来源用双层结构 `{"__tool_extra": {...}, "__function_extra": {...}}`（工具级字段 / `function` 级字段分开存放）；Responses 与 Anthropic 来源用扁平平铺（工具对象除已映射字段外的其余字段原样保留）
2. **chat 来源判别式**：`raw` 中 `__tool_extra` 键的**存在性**即「chat 来源」的结构标记，不依赖任何业务字段
3. **同协议零合成**：chat → chat 往返逐字还原，源工具没有 `type` 就继续没有——绝不凭空发明 `type`；源 `type` 为 `""` 时同样逐字还原为 `""`（双层来源路径不做任何合成）
4. **跨协议允许合成默认值**：跨协议编码边界允许补齐目标协议必填项。Responses / Anthropic 的 function 工具在 wire 上不带 `type`，故 chat 出站对外来 IR 在 `type` 缺失或为 `""` 时合成 `"type": "function"`；Responses 出站保留（缺失时补）`"type": "function"`；Anthropic 出站**按值映射且对所有来源一致**：`type` 为 `"function"` 或 `""` 时省略（其 tool-type 枚举无 `function`，自定义工具本身即 function 语义），`"custom"` / `web_search*` 等其余值逐字保留，缺失维持缺失
5. **`strict` 位置由协议决定**：chat 为 `function.strict`，Responses 为工具根部；跨协议时按目标协议落位
6. **出站禁止内部伪字段**：`__tool_extra` / `__function_extra` 仅存在于 IR，任何出站 JSON 都不得包含它们
7. **hosted 工具丢弃必须记 loss**：hosted `web_search*` 工具的目标协议不支持时丢弃，并记 `LossReason::UnsupportedByTarget` 进 `CallLog`；禁止静默丢弃，也禁止压成假 function 形状

### 上游协议请求/响应体 typed 化

Responses API 与 Anthropic Messages API 的请求体/响应体由 `sag_core::api` 下的 typed DTO 承载，规则与 chat 路径一致：

1. **DTO 只建模数据，不含映射逻辑**：DTO 只描述 wire 形状（字段、可选性、多态变体），字段翻译仍全部在 `sag-providers/src/codec/*` 中
2. **未知字段无损透传**：DTO 不使用 `deny_unknown_fields`，每个结构体带 `extra` 兜底；未建模字段（含上游已弃用字段）在反序列化 → 序列化往返中原样保留
3. **多态联合未知变体无损透传**：每个 `type` 判别联合都有 `Unknown(Value)` 兜底，未知 tag 或无法解析的载荷逐字保留，不报错、不丢弃
4. **`ir.raw` 仍双向承载无 IR 归宿的字段**：decode 侧把「typed 但 IR 无对应槽位」的字段与 `extra` 一并写入 `ir.raw`，encode 侧优先回填 typed 槽位、其余落 `extra`；native 透传链（body → `ir.raw` → 上游 body）保持无损
5. **语义校验先于 typed 解析**：`/v1/messages` 与 `/v1/responses` 的 handler 先做 JSON 语法检查，再跑能力预检查（Responses 的 `previous_response_id` / `store` / `background` 仍在 raw `Value` 上判定），最后才 typed 解析；形状不匹配返回 422，错误消息与既有文本一致（Anthropic 信封 / OpenAI 信封各自沿用）
6. **SSE 流式不 typed 化**：流式帧仍按 `Value` 逐帧处理，typed DTO 只覆盖非流式请求/响应体
7. **上游响应降级无损**：typed 解析失败时不得报错、也不得丢字段——`stop_details` / `container` 照常还原，未建模字段与未知顶层键全部进 `extra`/`ir.raw`，正文与 usage 仍尽量还原；同一降级路径下 usage 按字段降级，单个类型写错的子对象不得把整包计数归零
8. **容错输入保留**：input message 的 `role` 缺失或非字符串一律按 `"user"` 兜底后继续 typed 分派，禁止因必填字段不合法而丢弃消息内容

### Responses 请求 reasoning item 回放与角色化 content part

1. **native item 原位回放（JSON 级）**：Responses ingress 的 `input[].type = "reasoning"` 条目（含 `encrypted_content`、空 `summary`、`id` / `status`、可读字段与未知字段）在发往 Responses 上游时以**解析后 JSON 对象**原样回放到历史中的原位置；显式 `null` 不得被归一化成「缺省键」。保真是 JSON 语义级，不含字节顺序 / 数字格式。
2. **不重复、不合成空消息**：可读文本投影（`summary[].text` 等）只用于非 Responses 目标的文本翻译；Responses 目标不得把同一投影再编码成 assistant 消息，也不得为加密-only item 合成空的 assistant 兜底消息。
3. **非 Responses 目标不得携带原生数据**：`encrypted_content` / 原生 `id` / `status` / 未知元数据不得出现在 Chat / Anthropic 请求、IR 序列化 / loss 快照、路由 / 会话合成字段或 UI 预览正文中。注意：既有的 opt-in 原始 HTTP 请求体日志（`sag-router/src/middleware/http_log.rs` 的 `debug` 预览 / `trace` 全量）发生在隐私过滤**之前**；provider outgoing body `trace`（`sag-providers/src/base.rs`）发生在 dispatch 隐私处理**之后**，打印的是实际出站 body。二者均属独立既有行为，本变更不改变它们，也不可把它们当作「密文永不入日志」的保证。
4. **真实丢弃记具名 loss**：Chat / Anthropic 目标无法承载 native-only 回放数据时，必须在**实际尝试**上记录具名 loss（`LossReason::UnsupportedByTarget`，`value = null`，不写密文快照）；成功 native 往返不产生 loss。入口的 Chat 合成投影不记录该 loss，以免 native 路由误报。
5. **content part 按角色选型**：Responses 消息的 actual text part 在 assistant 角色下为 `output_text`，其余角色为 `input_text`；仅在有实际文本时添加 text part，不得在混排内容前合成空 `input_text` 占位；纯文本消息保留既有 scalar `content` 形态。仅 assistant 的 `refusal` part 作为独立、可表示的 part 保留（不得回退为普通 text）；user / developer / system 消息与顶层 `instructions` 中的 refusal 维持既有文本归一化（system 仍可 lift，不产生 loss）。Chat / Anthropic 出站将 assistant refusal 的可读内容投影为普通 `text`，不得把 Responses 形状的 part 原样注入外协议。既有 `role_mappings` 把 assistant 改成非 assistant 角色时，refusal 承载的内容按旧文本形态降级（纯文本列表回 scalar，混排列表用 role-correct `input_text`，其他 part 不动）。
6. **隐私边界**：native reasoning 的可读字段（`summary` / `content` / 未知字段）照常参与脱敏扫描；仅识别到的 string / `null` `encrypted_content` 作为密文不扫描（不扩展全局 `UNSCANNED_KEYS`，也不改变 media 的既有例外）。dispatch 对启用模式必须同时扫描 IR，不能因合成 Chat 视图为 `Clean` / `Detected` 而跳过 IR-only 字段；命中计数按视图分别报告，密文 / 明文敏感性不变。

### 响应翻译（Anthropic → OpenAI）

- `content` 块映射：`text` → `text`，`tool_use` → `tool_calls`
- `stop_reason` 映射：`end_turn` / `stop_sequence` → `stop`，`max_tokens` → `length`，`tool_use` → `tool_calls`
- Usage 直译：`input_tokens` → `prompt_tokens`，`output_tokens` → `completion_tokens`，`thinking_tokens` → `reasoning_tokens`（Anthropic Extended Thinking 专属）

### 角色映射

通过 `role_mappings` 配置将请求中的角色映射为上游支持的角色：
- 例如 `{ "developer" = "system" }` 将 developer 消息转为 system 消息
- 大小写敏感
- 空映射时零开销（不额外遍历）
- **Responses native 透传链只改写 message items**：`type` 缺省（EasyInput）或严格为字符串 `"message"` 的条目才参与映射与 refusal 文本降级；`reasoning` 等其他 typed item 的 `role` / `content` / 未知字段保持原样，显式 `null` / 非字符串 `type` 也不当作 message
- 可在管理面板 Provider 新增/编辑表单的 Advanced tab 中通过 Role Mappings 键值编辑器维护（无需手工编辑配置文件）

> **Anthropic 边界情况**：Anthropic 仅接受单条 system prompt。如果映射后产生多条 system 消息，只有第一条生效，其余被丢弃。

### Anthropic Extended Thinking 翻译

客户端 `reasoning_effort` 字段通过 7 档映射表翻译为 Anthropic 的 `thinking: {type: "enabled", budget_tokens: N}`：

| 档位 | `budget_tokens` | 场景 |
|------|----------------|------|
| `none` | **省略 thinking** | 不需要推理 |
| `minimal` | 1,024 | 简单事实查询 |
| `low` | 2,048 | 简单分类、格式化 |
| `medium` | 4,096 | 摘要、邮件、简单编码 |
| `high` | 8,192 | 复杂推理、多步逻辑 |
| `xhigh` | 16,384 | 深度分析、架构规划 |
| `max` | 32,768 | 极限推理 |

**递归降级**：约束 `budget_tokens ≤ max_tokens - 1024`（预留 1,024 token 输出余量）。若目标档位不满足，向下搜索第一个满足约束的档位；连 `minimal(1024)` 都塞不下则放弃 thinking。不悄悄抬高 `max_tokens`（避免成本不可预期）。

未知档位：不启用 thinking，与网关设计原则一致（不拒绝、不 panic）。

### Anthropic 缓存控制

当 `anthropic_cache_control = true` 时，自动在以下位置注入 `cache_control: {"type": "ephemeral"}`：
- System prompt 末尾
- 最后一条 tool 定义的末尾
- 对话历史中除最后一条外的所有 message

目的：上游缓存重复的 system prompt 和对话前缀，降低后续请求的 token 成本。

### API Key 策略

通过 `key_strategy` 控制多 key 时的选择方式：

| 策略 | 行为 |
|------|------|
| `fill_first` | 始终使用第一个 key，失败后尝试下一个 |
| `round_robin` | 请求轮询分发到每个 key |

单 key 时两种策略行为相同（validator 会对单 key + RoundRobin 发 warning）。

### 流式超时

`chunk_timeout_secs` 控制 SSE 流中两个 chunk 之间的最大空闲时间：
- `None`（默认）：无限等待
- `Some(n)`：超过 `n` 秒无数据 → 断开连接，返回超时错误
- 仅对流式请求生效；非流式请求使用 `timeout_secs`

### 原生流式透传（SSE 帧边界）

原生透传车道（Anthropic → Anthropic、Responses → Responses）由 provider 自行转发上游帧，不经 codec / IR。切帧之后如何包装帧，按以下判据：

- **仅适用于按分隔符切出的完整帧**：以 `data:` / `event:`（字段行）或 `:`（注释行）开头的帧按 SSE 原样转发，只补齐缺失的 `\n\n` 帧尾，不添加任何前缀
- 其余完整帧视为裸数据（既有兼容语义），补 `data: ` 前缀与 `\n\n` 帧尾
- SSE 注释（上游 keepalive / heartbeat，如 `: ping`）必须保持注释形态，禁止改写为 `data: : ping` —— 那会让客户端把它当成 payload 非 JSON 的 data 事件
- 帧边界 `\n\n` 与 `\r\n\r\n` 都识别；转发的帧统一以 `\n\n` 收尾
- **EOF 尾包是例外**：连接关闭时 buffer 里不足一个完整帧的残留（含无分隔符的裸 JSON 尾包与 `: tail` 注释尾包）原样发出，只补 `\n\n`，一律不加 `data: ` 前缀
- `id:` / `retry:` 字段行暂无专门的透传约定（不属本判据范围）

### Provider 禁用

`enabled = false` 时：
- 路由跳过该 provider 的所有 target
- 管理面板中显示为禁用状态
- 管理 API 仍可对其进行 CRUD 操作

### 模型白名单

`enabled_models` 非空时，只有列表中的模型可以使用该 provider。空列表（默认）= 允许所有模型。

## 配置 Schema

参见 [配置 — Provider 完整字段](/guide/configuration#provider-完整字段)

## 功能边界

### 包含
- OpenAI 和 Anthropic 适配器
- 请求/响应格式翻译
- 角色映射
- Anthropic 缓存控制注入
- API Key 选择策略
- Provider 级别的 headers 和 body_overrides

### 不包含
- 流式响应的 chunk-by-chunk 翻译（SSE 透传）
- 图片生成以外的多模态（当前仅 OpenAI 图像生成端点）
- Provider 级别的 rate limiting（由熔断器处理上游 429）

## 与其它模块的交互

- **路由**：选择 provider 和 real_model
- **调度**：调用 provider.chat() / provider.chat_stream()
- **配置**：provider 配置加载和热重载

## 变更记录

- [0012 Responses reasoning item 原位回放与角色化 content part](changes/0012-responses-reasoning-replay-and-role-aware-content.md)
- [0011 原生流式车道保留 SSE 注释帧](changes/0011-sse-comment-passthrough.md)
- [0010 Responses 流式 item 载荷保真与已知 bookkeeping 帧不外泄](changes/0010-responses-stream-item-payload-fidelity.md)
- [0009 Responses 流式终点帧按 finish reason 区分 `response.incomplete`](changes/0009-responses-incomplete-terminal-event.md)
- [0008 Responses / Anthropic 请求响应体 typed 化（无损透传）](changes/0008-typed-wire-dtos-responses-anthropic.md)
- [0007 跨 codec 工具字段保真（统一 `IrTool.raw` 双层约定）](changes/0007-tool-raw-cross-codec-fidelity.md)
- [0004 供应商 role_mappings 编辑入口](changes/0004-role-mappings-editor.md)
- [0002 Anthropic reasoning_effort 翻译](changes/0002-anthropic-reasoning-effort.md)
- [0001 初始化](changes/0001-initial.md)
