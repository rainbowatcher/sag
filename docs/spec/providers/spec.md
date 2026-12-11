---
created: 2026-06-03
updated: 2026-10-29
---

# 供应商 — 规格

## 关键文件

- [sag-providers/src/traits.rs](../../../sag-providers/src/traits.rs) — `LlmProvider` trait 定义
- [sag-providers/src/base.rs](../../../sag-providers/src/base.rs) — 共享构建逻辑（HTTP client、headers、body_overrides 合并）
- [sag-providers/src/openai.rs](../../../sag-providers/src/openai.rs) — OpenAI 适配器
- [sag-providers/src/anthropic.rs](../../../sag-providers/src/anthropic.rs) — Anthropic 适配器（请求/响应翻译 + 缓存控制注入）
- [sag-providers/src/util.rs](../../../sag-providers/src/util.rs) — 共享工具函数
- [sag-providers/src/codec/tool_raw.rs](../../../sag-providers/src/codec/tool_raw.rs) — `IrTool.raw` 双轨约定的唯一实现点（双轨读取 + 展开写入）
- [sag-providers/src/lib.rs](../../../sag-providers/src/lib.rs) — `create_provider()` 工厂函数
- [sag-core/src/types.rs](../../../sag-core/src/types.rs) — `normalize_reasoning_effort()` 方法
- [sag-core/src/api/mod.rs](../../../sag-core/src/api/mod.rs) — 上游协议 wire DTO 的模块入口（`anthropic` / `responses`）
- [sag-core/src/api/anthropic.rs](../../../sag-core/src/api/anthropic.rs) — Anthropic Messages API typed DTO（75 个公开类型，`extra` 透传 + `Unknown(Value)` 联合兜底）
- [sag-core/src/api/responses.rs](../../../sag-core/src/api/responses.rs) — OpenAI Responses API typed DTO（145 个公开类型，`type_tagged_union!` 按 tag 分派）
- [sag-core/src/http_client.rs](../../../sag-core/src/http_client.rs) — 共享 `build_http_client()`：proxy 策略 + 连接池 idle 调优（`POOL_IDLE_TIMEOUT` / `POOL_MAX_IDLE_PER_HOST`）
- [sag-router/src/routes.rs](../../../sag-router/src/routes.rs) — 请求入口归一化调用点

## 核心设计

### Provider 创建数据流

```mermaid
flowchart TD
    A[ProviderConfig] --> B{provider_type}
    B -->|openai| C[OpenAiProvider::new]
    B -->|anthropic| D[AnthropicProvider::new]
    C --> E[Arc<dyn LlmProvider>]
    D --> E
    E --> F[Provider Registry]
```

### Trait 设计

```rust
#[async_trait]
pub trait LlmProvider: Send + Sync {
    fn name(&self) -> &str;

    async fn chat(
        &self,
        request: &ChatCompletionRequest,
        real_model: &str,
        api_endpoint: &str,
        target_extra: &HashMap<String, serde_json::Value>,
        timeout_secs: u64,
    ) -> sag_core::Result<ChatCompletionResponse>;

    async fn chat_stream(
        &self,
        request: &ChatCompletionRequest,
        real_model: &str,
        api_endpoint: &str,
        target_extra: &HashMap<String, serde_json::Value>,
        timeout_secs: u64,
    ) -> sag_core::Result<Pin<Box<dyn Stream<Item = StreamChunk> + Send>>>;

    async fn chat_image(
        &self,
        _request: &ImageGenerationRequest,
        _real_model: &str,
        _target_extra: &HashMap<String, serde_json::Value>,
        _timeout_secs: u64,
    ) -> sag_core::Result<ImageGenerationResponse>; // 默认 BadRequest

    // 可选原生扩展（均有默认「不支持」实现）：
    // anthropic_messages / anthropic_messages_stream
    // responses_native / responses_stream_native
}
```

核心三方法 `chat` / `chat_stream` / `chat_image` 接收 OpenAI 格式 request，返回 OpenAI 格式 response；`chat` / `chat_stream` 必须实现，`chat_image` 默认返回 BadRequest。翻译逻辑内聚在各实现中。另提供可选原生扩展方法（`anthropic_messages`、`anthropic_messages_stream`、`responses_native`、`responses_stream_native`），默认「不支持」，由对应适配器覆盖。

## 关键决策

### 统一 trait vs 每个供应商独立接口

选择统一 `LlmProvider` trait：核心三方法（`chat` / `chat_stream` / `chat_image`）保证统一调用面，另有可选原生扩展方法供需要原生协议的适配器覆盖。

**Trade-off**:
- ✅ 调用方（dispatch）不需要知道供应商类型，统一调用
- ✅ 添加新供应商只需实现 trait，dispatch 代码零改动
- ❌ 不是所有供应商都支持所有端点（如图像生成、原生协议），不支持的方法走默认实现并返回 `AppError::BadRequest`
- ❌ 翻译逻辑完全内聚，跨供应商的共享逻辑（如 body_overrides 合并）需要提取到 base.rs 中

### Anthropic 翻译的复杂度

Anthropic Messages API 与 OpenAI Chat Completions API 存在结构性差异：

| 差异点 | 处理方式 |
|--------|---------|
| System prompt | Anthropic 独立 `system` 字段，OpenAI 在 messages 中。翻译时提取所有 system 消息合并后移除 |
| Content blocks | Anthropic 使用 content blocks 数组，OpenAI 使用 content string。翻译时互转 |
| Tool calls | Anthropic `tool_use` ↔ OpenAI `tool_calls` |
| Developer role | Anthropic 不支持。通过 role_mappings 处理 |
| Cache control | Anthropic 原生支持 ephemeral cache。自动注入，OpenAI 忽略 |

**Trade-off**: 人工翻译 vs 使用中间格式：
- 人工翻译（当前方案）：代码量更大，但完全控制翻译质量，可以处理边界情况
- 中间格式：需要定义同时兼容两种 API 的中间格式，增加一层抽象，但翻译逻辑可以更通用

选择人工翻译是因为 Anthropic 和 OpenAI 的差异是**结构性**的（不只是命名差异），中间格式无法消除复杂度，反而增加理解成本。

### API Key 策略：FillFirst vs RoundRobin

`fill_first` 始终使用第一个 key，失败后才尝试下一个。`round_robin` 在每次请求时轮转 key。

**Trade-off**:
- FillFirst 实现简单，大多数部署只有 1 个 key，无额外开销
- RoundRobin 适合有多个 key 需要负载均衡的场景，但需要跨请求维护计数器

RoundRobin 计数器通过 `DispatchRuntime` 中的 `Arc<AtomicUsize>` 维护，与 `fill_first` 共享同一 `key_strategy` 选择路径。

### Body Overrides 合并顺序

客户端请求体 → provider `body_overrides` → `model_overrides[real_model]` → target `extra` → strip（`strip_fields` / `model_strip_fields` 最终净化），后覆盖前；strip 为硬性移除，优先于一切 override。

**Trade-off**: 这个顺序允许 provider 设置默认参数，target 可以覆盖特定目标。但也意味着 target 无法"恢复"被 provider overrides 覆盖的客户端字段；若字段被 strip 列出，则无论哪层 override 写入都会被移除。

### Provider 表单 role_mappings 编辑入口

Provider 新增/编辑表单（`ProviderAddForm.vue` / `ProviderEditForm.vue`）在 Advanced tab 通过 `KvEditor` 暴露 `role_mappings`（`Record<string, string>`）编辑入口。管理 API 的 PUT 对缺省字段采用「保留旧值」语义，故编辑表单不能无条件发送解析结果：保存时对解析出的映射与服务端 `provider.role_mappings` 做 `JSON.stringify` 脏检查，仅在变化时携带该字段——未变化不发送（保留旧值），主动清空发送 `{}`（清空映射）。新增表单无旧值，仅当映射非空时放入 POST payload。

**Trade-off**:
- ✅ 同时满足「未触碰不覆盖」与「主动清空」两种用户意图
- ❌ 以字符串比较判断语义变化，等价但键序不同的映射会被视为脏（编辑器内键序稳定，影响可忽略）

### Anthropic reasoning_effort → thinking 翻译

客户端 `reasoning_effort` 经 7 档映射表 + 递归降级算法翻译为 Anthropic `thinking.budget_tokens`。

**设计决策**：

| 决策 | 内容 |
|------|------|
| 映射表 | 固定 7 档 `(none/minimal/low/medium/high/xhigh/max)` → 绝对值 `(0/1024/2048/4096/8192/16384/32768)` |
| 递归降级 | 从目标档位向下搜索第一个满足 `budget ≤ max_tokens - 1024` 的档位 |
| 不自增 max_tokens | 若 `max_tokens=1024`（默认），所有档位均无法启用 thinking——用户需显式设大 `max_tokens` |
| 未知档位 | 不 panic、不启用 thinking，与网关设计原则一致 |

**Trade-off**:
- ✅ 固定映射表简单、可预测，不会因模型或请求上下文产生意外行为
- ✅ 递归降级保证 `budget_tokens` 始终有效，不会因档位过高而放弃 thinking
- ❌ 绝对值映射无法适配所有模型上下文（如超长 context 时适当降低 budget 更合理）
- ❌ 不自增 `max_tokens` 意味着默认配置下 thinking 不生效——需文档引导用户显式设置

### Anthropic 缓存控制注入

在 system prompt、tools、conversation history 中插入 `cache_control: {"type": "ephemeral"}` 断点。默认启用。

**Trade-off**:
- ✅ 对用户透明，显著降低重复请求的成本
- ❌ 改变了请求内容，可能影响某些边缘场景（如用户精确控制 prompt）
- 通过 `anthropic_cache_control = false` 可关闭

### `IrTool.raw` 双轨约定与共享 helper

三个 codec 对 `IrTool.raw` 各持一套布局（chat 双层 / Responses、Anthropic 扁平），布局差异曾导致四个跨 codec 缺陷（丢 `type`、丢 `strict`、泄漏内部伪字段、hosted 工具压成假 function 形状）。修复采用 D′：**不动 decode 布局，在 encode 侧兼容读取两种布局**，实现收敛到 `sag-providers/src/codec/tool_raw.rs`。

| 决策 | 内容 |
|------|------|
| 判别式 | 「chat 来源」= `raw` 中 `__tool_extra` 键的存在性（`is_dual_layer`，结构标记，非业务字段；空对象 `{}` 也算双层） |
| 双轨读取 | `tool_extras`：有 `__tool_extra` → 工具级字段取自它、`function` 级取自 `__function_extra`；无 → `raw` 自身即工具级字段，其中 `strict` 提升到 function 级（OpenAI 语义） |
| 展开写入 | `merge_extras` 把两层展开到目标协议的工具根部（`or_insert`：调用方已写的 `name` / `description` / `parameters` / `type` 优先），`is_reserved_key` 保证内部伪字段永不出现在 wire 上 |
| 同协议零合成 | chat → chat 仍走原路径，`type` 只从 `__tool_extra` 还原，不凭空发明 |
| 跨协议合成默认值 | chat 出站对外来扁平 IR 在 `type` 缺失或为 `""` 时补 `"type": "function"`；Anthropic 出站**按值**省略 `type`（`"function"` 与 `""` 一律省略，对所有来源一致），其余值（`"custom"`、`web_search*`）逐字保留，缺失维持缺失 |
| hosted 丢弃记 loss | hosted `web_search*` 落 chat 目标时丢弃并记 `LossReason::UnsupportedByTarget`，经 `encode_losses` 通道进 `CallLog` |

**Trade-off**:
- ✅ 四个同根因缺陷同修；chat ↔ chat 字节不变，回归面收敛在跨协议编码
- ✅ 约定只有一个实现点，新增 codec 接 helper 即可，避免再次漂移
- ❌ IR 仍存在两种布局，未做一次性迁移；helper 需长期维护双轨读取分支
- ❌ 改 decode 布局（统一为双层）看似更整齐，但会重写三个 codec 的 pinned round-trip 断言与 hosted 形状测试，收益不抵风险

### 上游协议请求/响应体 typed 化

`codec/{anthropic,responses}.rs` 的 decode / encode 吃 typed DTO（与 `codec/chat.rs` 对齐），DTO 位于 `sag-core/src/api/`，三方共享：`sag-router` 在 handler 边界反序列化请求体，`sag-providers` 的 codec 做映射，`sag-dispatch` 在 `LlmProvider` 原生方法边界序列化回 `Value`。

| 决策 | 内容 |
|------|------|
| DTO 放 `sag-core` 而非 `sag-providers` | router 不依赖 providers 的 codec 内部类型；放 core 后三个 crate 共享同一份类型，无需在 router 复制结构 |
| 无 `deny_unknown_fields` + 每结构体 `#[serde(flatten)] extra` | 未知**字段**必须透传（严格性只留给配置枚举）；`extra` 同时取代旧实现里「`KNOWN` 白名单 + 逐字段特判拷贝」的两处维护 |
| 多态联合：untagged 序列化 + 按 `type` 反序列化 + `Unknown(Value)` | 变体都保留不校验的 `kind: String` 且字段多可省，纯 `untagged` 会被「全可选」变体吞掉；改为读原始 `type` 精确分派，未知 tag / 不可解析载荷落 `Unknown` |
| 弃用字段不建模（例外：Anthropic 采样三件套） | `truncation` / `user` / `prompt_cache_retention` / `reasoning.generate_summary` / `tools[].connector_id` 靠 `extra` 透传；`temperature` / `top_p` / `top_k` 是 `chat ingress → IR sampling → anthropic upstream` 的活跃输入，保留 typed 并加弃用注释 |
| 边界仍保留 `Value` | `LlmProvider` 原生方法（`anthropic_messages` / `responses_native` 及 stream）签名不变，转换收敛在 dispatch 的 `body_to_value`；SSE 帧继续用 `Value` |
| 上游响应 lenient 降级（降级也必须无损） | typed 解析失败时不报错：读字符串信封 + 逐块/逐项 `Unknown`，并显式还原 `stop_details` / `container`、把整包 body 收进 `extra`（降级恰是 body 携带 DTO 表达不了形状时触发，不得成为丢字段的路径）；保持旧 `decode_response(&Value)` 永不失败且不把非规范上游体变成空响应。`sag-providers/src/anthropic.rs::parse_anthropic_response` 与 `sag-dispatch` 的 `decode_anthropic_response` 互指 NOTE 维持同步 |
| usage 按字段降级 | `responses_usage` / `anthropic_usage` 服务流式帧，typed 解析失败时退回逐字段直读（计数器 + cache / reasoning 明细各自独立），一个坏子对象不得把整包 usage 归零（否则「坏一个字段」被放大成「整次调用计数丢失」） |
| `parse_faithful` round-trip 守护（两 codec 同源） | `#[serde(default)]` 字段会被朴素 `from_value` 合成调用方没发的键（Responses 侧 `tool_choice.allowed_tools` / `file_search.vector_store_ids`）；解析后回序列化必须与原值逐字相同才收 typed，否则保留 `Unknown(Value)`。Anthropic 侧 `ToolUseBlock.input` / `ServerToolUseBlock.input` 用 `Option<Map<String, Value>>`（`skip_serializing_if = "Option::is_none"`）表达三态：缺 `input` → `None` → 不长键；显式 `"input": {}` → `Some(空 map)` → 逐字回 `"input": {}`；非空 → 原样回。三态在 DTO 上就成立，所以 `decode_response` 的 Raw 臂（直接序列化 typed block、不经桥接）也保真，不再需要靠 round-trip 不等值绕路。IR 没有「参数缺席」状态，故 `tool_use` 的 `input` 在 IR 侧物化为 `arguments = {}`，egress 恒回 `input: {}`（与 Chat 侧 `arguments: "{}"` 同源）。Responses 侧（`tool_choice` / `tools` / `input` / `output`）与 Anthropic 侧四个桥接共用同一判据 |
| 容错输入：`role` 缺失或非字符串都按 `"user"` | typed `MessageItem.role` 必填，但旧 `Value` 解码器容忍非规范输入（`as_str().unwrap_or("user")`）；守卫因此放宽为「缺失**或非字符串**」都补 `"user"` 后重走 typed 分派，避免整条丢弃用户内容 |
| 422 顺序与消息不动 | Responses 的 stateful / background 预检查在 raw `Value` 上先跑（body 连 typed 都过不去时仍报「不支持该能力」），typed 解析在其后；`reject_unsupported(_mode)` 保持 `&Value` 与原文消息 |

**Trade-off**：

- ✅ 字段访问有编译期约束，新增字段只需改 DTO 一处，不再同步维护白名单与特判拷贝
- ✅ 未建模字段 / 未知联合变体无损往返，native 透传链不再依赖「记得改白名单」
- ✅ 请求体形状错误从静默 loss 变成 handler 边界的 422（与 chat 的 typed 拒绝语义一致）
- ❌ DTO 体量大（Anthropic 75 / Responses 145 个公开类型），与官方 schema 同步是长期维护成本；官方新增字段在补 DTO 前仍只能经 `extra` 透传
- ❌ 多态联合的序列化（`untagged` 派生）与反序列化（宏按 tag 分派）不是同一套逻辑，读代码需对照变体列表
- ❌ 上游响应多一条 lenient 降级分支，属「typed 化不损失健壮性」的额外成本

### Responses 请求 reasoning item 回放与角色化 content part

Responses ingress 的 `input[]` 里，`reasoning` item 是**native-only 数据**：`encrypted_content`、`id` / `status`、空 `summary` 与未知字段都无法进入 IR 的文本投影，却可能决定上游是否接受下一轮请求。设计把「回放数据」与「给外协议的可读投影」分开承载：

| 决策 | 内容 |
|------|------|
| request-only `ReasoningInputItem`（`sag-core/src/api/responses.rs`） | `InputItem::Reasoning` 不再是裸 `ReasoningItem`，而是「typed 视图 + 解析后 JSON 对象」。`ReasoningItem` 的 `skip_serializing_if` 会把显式 `null` 归一成缺省键；wrapper 用原始 `Value` 序列化，回放不丢显式 `null` / 未知 / 未来形状。`OutputItem` 与输出 DTO 不变 |
| message 级 sidecar `IrMessage::native_responses_reasoning` | `#[serde(skip)]`：客户端 Chat / Responses `extra` 反序列化不能填入（不可伪造），IR 序列化 / loss 快照不带出密文。只有 Responses 编码器消费它；Chat / Anthropic 编码器只读 `content` 上的文本投影。opt-in 原始 HTTP debug/trace body 与 provider trace 在本变更前已独立存在，不属于该 sidecar 保证 |
| JSON 级保真 | sidecar 保存的是**解析后 JSON 对象**：显式 `null`、`summary: []`、`id` / `status`、`encrypted_content`、未知字段都保留；key 顺序 / 数字格式不承诺 |
| decode 只做「有文本才投影」 | `summary[].text` + 未建模 `content[].text` 非空时才生成 `IrContentBlock::Reasoning`；加密-only item 的 `content` 为空，外部目标不会得到空 assistant 轮次 |
| typed 无法建模的 reasoning 也保存 | `InputItem::Unknown` 中 `type = "reasoning"` 的对象同样进入 sidecar（文本投影从 JSON 尽力提取）。旧的 structural-drop loss 会快照整个对象（含密文），此处改为原位保存、不记 loss |
| encode 原位发射 + 纯投影消息 `continue` | `encode_input_items` 先按原顺序发射 sidecar item；`is_native_reasoning_projection()`（有 sidecar 且 content 只剩 Reasoning 投影）直接跳过该 IR 消息，避免把同一 summary 再编码成 assistant `output_text`，也避免合成空消息。普通消息不额外分配过滤 Vec |
| 工具调用分支 | 同一 IR 消息带 `tool_calls` 时，旧行为（`summary` → synthesized reasoning item）只在**没有** sidecar 时保留；native item 原位在前，顺序与 input 历史一致 |
| 角色化 text part | `encode_message_item` 的 text part 类型由角色决定：assistant → `output_text`，其余 → `input_text`（官方 schema 的 assistant output message 只接受 `output_text` / `refusal`）。仅当有实际文本时才插入 text part；混排内容不再在头部合成空 `input_text`；纯文本消息继续走 scalar `content`。Responses decode 仅将 **assistant** 的 `refusal` part 保留为独立 `IrContentBlock::Refusal`（user / developer / system / instructions 仍归一化为 `Text`，system lift 不丢），native 编码器逐字回传 `{"type":"refusal"}`，Chat / Anthropic 编码器只投影为普通 `text`（Chat 的未知 `Raw` part 仍逐字透传）；既有 `role_mappings` 把 assistant 改成非 assistant 时，refusal 承载的文本列表降级回旧形态（纯文本 scalar / 混排 `input_text`，其他 part 保留） |
| loss 记录在实际目标尝试上 | `IrRequest::native_reasoning_replay_losses()` 为每个 sidecar item 生成 `messages[i].native_responses_reasoning[j]:unsupported_by_target`，`value = null`。Responses 目标不调用它；Chat / Anthropic 目标由 `dispatch/chat/mod.rs` 在**实际尝试**内并入 encode 累积器并 warn。入口 `routes.rs` 的 Chat 合成投影不记录（车道未定，记录会让 native 路由误报）。成功 native 往返零 loss |
| IR 隐私扫描不受 Chat 视图门控 | 隐私启用时 `dispatch/chat/mod.rs` 先扫描合成 Chat 请求，**无论其结果**都再扫描实际 IR（`ir: None` 时仍按既有回退从 Chat 请求解码）；Masked / Detected / Blocked 三个通道都按两视图合并判定与还原 map。命中计数按视图分别报告（`hits` = Chat 计数、`ir_hits` = IR 计数），不求和，避免共享文本双计 |
| 隐私遍历 | `mask_ir` 新增 sidecar 遍历：`summary` / `content` / 未知字段照常走 `scrub_json`；仅**识别到的 string / `null` `encrypted_content`** 跳过（像 media 一样不透明），不扩展全局 `UNSCANNED_KEYS`，结构化值仍扫描；`id` / `type` / `url` 等继续按既有 `UNSCANNED_KEYS` 策略跳过 |

**Trade-off**：

- ✅ encrypted-only reasoning item 可在 Responses 历史中原位回放，显式 `null` / 未知字段不再被 typed 归一化，第二轮请求不再因伪造空消息被上游 400
- ✅ native-only 数据与文本投影分离：外协议仍拿到可读文本，但密文 / 原生元数据不进入 Chat / Anthropic 请求、IR 序列化 / loss 快照或 `loss_summary`（opt-in 原始 HTTP debug/trace body 与 provider trace 是独立既有行为，不在本保证内）
- ✅ loss 只在真正丢弃的尝试上出现，native 路由不会被入口合成投影误报
- ❌ `IrMessage` 新增一个恒跳过的字段与两个谓词，`InputItem::Reasoning` 换 wrapper；读代码需知道「sidecar = 回放数据，content = 投影」
- ❌ 保真是 JSON 语义级，不承诺字节顺序；显式 `null` 之外的 typed 缺省行为仍由 DTO 决定

### Responses 流式 item 生命周期与终止载荷

`codec/responses.rs` 的流式两侧（入口 `stream_encoder` / 上游 `stream_decoder`）各自维护一份 item 生命周期状态，而不是把 item 当无状态帧处理：

| 决策 | 内容 |
|------|------|
| 编码器累积在途 item 载荷 | `StreamEncodeState` 的 `open_call_id` / `open_name` / `open_args` / `open_text` 记住 `added` 帧发出的标识与已累积的正文 / 参数，`completed_items: BTreeMap<u32, Value>` 记录已关闭 item |
| `added` 与 `done` 共用 index 派生 id | `function_call` / `message` / `reasoning` 分别为 `fc_{index}` / `msg_{index}` / `rs_{index}`，客户端据此把两帧对上 |
| `done` 发完整 item，不是空壳 | 每个 `OpenItem` 变体都写全 `call_id` / `name` / `arguments` 或 `content` / `summary`；终止帧的 `response.output` 由 `completed_items` 按升序渲染，不再写死 `[]`。若只发 `{type, status}`，累积 delta 的客户端看起来正常，直接读 `done` / `output` 的 SDK 客户端则静默拿到空参数 |
| `done` 是权威替换而非增量 | OpenAI 真实流既在 `output_item.done` 发完整 item，也在 `response.completed.output` 发完整数组，所以按 delta 累积的客户端必须把 `done` 视为替换 |
| 解码器改为有状态 | `stream_decoder()` 返回 `FnMut`，内部 `StreamDecodeState { deltas_seen, open_items }`；`decode_stream_frame` 保留为逐帧无状态包装（每调用新建 state），供单帧场景与既有调用方 |
| `done` 只在 delta 缺席时供载荷 | 不变式见下；`function_call` 在 `added` 缺席时兼发一次 `ToolCallStart`，`message` / `reasoning` 分别拼 `content` / `summary` 的 part 文本 |
| 已知 bookkeeping 返回空 vec | `in_progress`、`content_part.*`、`output_text.done`、`function_call_arguments.done`、`reasoning_*` 终止帧、annotation、宿主工具项（`web_search_call`）与 `message` / `reasoning` 的 `output_item.added` 都解出空 vec。落 `Raw` 会被逐字转发到别的协议出口 |
| 保留 `Raw` 的非 catch-all 边界 | 非 JSON 载荷、顶层 `error`、无 `type`、SSE 注释 / 无 `data:` 兜底、通用未知 `type` 仍发 `Raw`——同协议透传车道靠它转发上游新增事件，静默吞掉比外泄更危险 |
| `End` 也要收尾 | 流在 item 仍打开时结束，`End` 先 `close_open_item` 再合成终止帧；`Finish` / `End` 仅在 `completed == false` 时合成，`Raw` 已带 `response.completed` 时不重复发 |
| 无状态入口不带 item 历史 | `encode_stream_event` 的 `Finish` 分支传 `&[]`，仍是 `output: []`；与 0009 的 `terminal_event_fields` 映射共用同一终止帧形状 |

**Trade-off**：

- ✅ 工具调用的 `arguments` 在「有 delta / 无 delta」两种上游行为下都恰好到达 IR 一次
- ✅ 终止帧的 `response.output` 与 OpenAI 真实流同形，SDK 客户端不再拿到空参数
- ✅ 跨协议出口不再泄漏 Responses bookkeeping 帧，且未牺牲同协议透传能力
- ❌ 两侧各多一份状态（编码器 5 个字段、解码器 2 个容器），`decode_stream_frame` 与 `stream_decoder` 并存需按场景选对入口
- ❌ bookkeeping 白名单需随上游新增事件维护：漏登记的事件会以 `Raw` 外泄（这是有意选择的失败方向，便于发现）

### 原生流式车道的帧包装判据

两条原生透传流的读循环（`OpenAiProvider::responses_stream_native_inner` / `AnthropicProvider::messages_stream_native`）不再用「非 `data:` / `event:` 就包 `data: `」的二值判据，而是区分 SSE 帧与裸数据：

| 决策 | 内容 |
|------|------|
| 三种「已是 SSE」形态 | `data:`（字段行）、`event:`（字段行）、`:`（注释行）全部原样转发；注释帧与字段行同等对待。判据只对**按分隔符切出的完整帧**生效 |
| 裸数据兼容分支不变 | 仅当完整帧既非字段行也非注释时才补 `data: ` 前缀与 `\n\n` 帧尾 |
| EOF 尾包例外 | 连接关闭时 buffer 里不足一个完整帧的残留（含裸 JSON 尾包与 `: tail` 注释尾包）原样发出、只补 `\n\n`，一律不加 `data: ` 前缀（既有行为，本次未改） |
| 为什么注释不能包 | `data: : keepalive` 是一个 payload 非 JSON 的 data 事件，客户端的注释语义（keepalive / heartbeat）彻底丢失；上游的 `: OPENAI_PROCESSING` 一类心跳会被读成错误事件 |
| 切帧不受影响 | `util.rs::find_sse_boundary` 同时识别 `\n\n` 与 `\r\n\r\n`，注释帧本就被正确切出；缺陷只在切帧后的包装步骤 |
| 抽出 drain seam（每文件一份） | 读循环只把字节 append 进 `buffer`，切帧 + 包装移入同文件的 `drain_{responses,anthropic}_native_frames` / `wrap_{responses,anthropic}_native_frame`：测试可以逐片喂入字节，确定性地钉住跨 chunk 行为（TCP flush + sleep 无法保证 hyper 不合并分片）。两条车道各一份而不共享，避免把两种协议的旁路提取闭包也抽象进来 |
| 帧尾统一 `\n\n` | CRLF 帧转发时保留帧内 `\r\n`、末尾改写为 `\n\n`（既有行为，本次未改） |
| 不新增字段行透传 | `id:` / `retry:` 仍落在裸数据分支；未在缺陷范围内，不顺手扩展 |

**Trade-off**：

- ✅ 上游心跳 / keepalive 注释不再被改写为畸形的 data 事件，客户端可以继续用注释判断连接存活
- ✅ 裸数据兼容语义（非 SSE 帧补 `data: `）逐字不变，旧上游无需改动
- ✅ 判据只多一个前缀条件，两条车道对称，无需引入共享抽象
- ❌ 判据仍是前缀匹配而不是完整的 SSE 解析：以 `:` 开头的裸数据（非 JSON，本就不可能）会被当注释转发；代价可接受
- ❌ `id:` / `retry:` 仍无约定，如上游开始使用需另立变更

### 共享 HTTP client 连接池 idle 调优

`build_http_client`（`sag-core/src/http_client.rs`，provider + admin 共享）在模块级写死连接池常量，用于降低 stale 连接复用导致的流中途 `peer closed connection without sending TLS close_notify`：

| 常量 | 取值 | reqwest 默认 |
|------|------|--------------|
| `POOL_IDLE_TIMEOUT` | `30s` | `90s` |
| `POOL_MAX_IDLE_PER_HOST` | `4` | `usize::MAX` |

**设计决策**：

| 决策 | 内容 |
|------|------|
| 写死而非配置化 | 连接层需快速实测迭代；上游 idle 差异按部署而变，配置化收益低、误配风险高 |
| 只调 idle 池 | 两个常量只约束空闲池中可被复用的连接，**不截断在途流**——与 client 级 total timeout 截断长流有本质区别 |
| 禁回退 total timeout | 成功流式响应不受 client 级总 deadline 约束（非流式 request-level `timeout`，流式 TTFB + 可选 chunk idle）；给 `build_http_client` 加回 `.timeout(...)` 会重新掐断健康长流 |
| 调参顺序 | 若 TLS 握手率升高，优先上调 `POOL_MAX_IDLE_PER_HOST`，不优先降低 idle；若上游/proxy idle 更短，再下调 idle 并保留 10–15s 余量 |

**Trade-off**:
- ✅ 改动面小、见效快，不触碰 failover / 流式超时语义
- ✅ 与 0006 流式超时边界兼容（0006 负责「已开始的流不被总超时掐断」；本变更负责「减少拿到已死连接」）
- ❌ 只能降低 stale 复用概率，**不修**「已断的流」（那是方案 C′ 的范围）
- ❌ 取值写死，极端上游 idle 更短的部署需实测后手工调整
- ❌ admin 临时测试客户端经共享 builder 获得相同池默认（短探测请求可接受）

## 不变式

- `create_provider()` 是创建 provider 的唯一入口
- `IrTool.raw` 存在两种布局：chat 来源为双层 `{"__tool_extra", "__function_extra"}`，Responses / Anthropic 来源为扁平平铺；`__tool_extra` 键的**存在性**是「chat 来源」的唯一判别式
- 同协议（chat ↔ chat）工具往返零合成：源工具无 `type` 时出站也不得出现 `type`，源 `type` 为 `""` 时逐字往返为 `""`
- 跨协议编码边界允许合成目标协议必填默认值（chat 出站对缺失或 `""` 的 `type` 补 `"type": "function"`；Responses 出站保留/补 `"type": "function"`；Anthropic 出站按值省略 `"function"` / `""`，对所有来源一致）
- `strict` 位置由目标协议决定：chat 为 `function.strict`，Responses 为工具根部
- 任何出站 JSON 不得包含 `__tool_extra` / `__function_extra` 内部伪字段
- hosted `web_search*` 工具无法映射到目标协议时必须丢弃并记 `LossReason::UnsupportedByTarget`，禁止静默丢弃或压成假 function 形状
- 所有 provider 实现 `Send + Sync`，可在线程间安全共享
- Anthropic 适配器仅接受单条 system message（多条会合并或丢弃）
- `base_url` 必须以 `://` 结尾（validator 检查）
- `build_http_client` 在 proxy 与 direct 两分支均应用 `POOL_IDLE_TIMEOUT` / `POOL_MAX_IDLE_PER_HOST`；这两个常量由单元测试钉住，静默改值会失败
- `build_http_client` 的 pool 选项只约束 idle 池，不截断在途 stream body
- 上游协议 DTO 不得使用 `deny_unknown_fields`；未建模字段必须经 `extra` 往返
- 每个 `type` 判别联合必须有 `Unknown(Value)` 兜底变体，未知 tag / 不可解析载荷逐字透传
- `ir.raw` 双向承载「typed 但 IR 无归宿」的字段：decode 侧写入，encode 侧回填 typed 槽位（已合成值优先，`or_insert` 不覆盖）
- 上游响应 lenient 降级必须无损：`stop_details` / `container` 显式还原，`extra` 收下整包 body，未建模字段与未知顶层键一个不丢
- usage 解析按字段降级：typed 解析失败时逐字段直读，单个坏子对象（`input_tokens_details` / `cache_creation` 等）不得把整包计数归零
- 联合桥接必须过 `parse_faithful` round-trip：回序列化与原值逐字相同才收 typed，否则保留 `Unknown(Value)`，禁止凭空合成 `"input": {}` 一类默认值；不经桥接的路径（`decode_response` 的 Raw 臂序列化 typed block）靠 DTO 上「缺省不序列化」的 `Option` 属性兜底（`ToolUseBlock.input` / `ServerToolUseBlock.input` 即此三态：缺 → 不长键，显式 `{}` → 回 `{}`，非空 → 原样）
- input message 的 `role` 缺失或非字符串一律按 `"user"` 兜底，不得丢弃消息内容
- `IrMessage::native_responses_reasoning` 是 `#[serde(skip)]` 的 message sidecar：客户端 JSON 不可写入、IR 序列化 / loss 快照不输出，只有 Responses 编码器消费；回放为 JSON 语义级（显式 `null` / 未知字段 / 空 `summary` / 密文保留，不承诺字节顺序）
- 非 Responses 目标不得下发 native reasoning 数据；实际丢弃记 `messages[i].native_responses_reasoning[j]:unsupported_by_target` 且 `value = null`，成功 native 往返与入口 Chat 合成投影均不产生该 loss
- Responses 消息的 actual text part 按角色选型（assistant `output_text`，其余 `input_text`），只有实际文本才出现，不得合成空 `input_text` leading part；带 Responses sidecar 的可读投影在 Anthropic 出站编码为 `text`，不得伪造无签名的 `thinking`
- 隐私启用时 dispatch 必须同时扫描 Chat 视图与 IR（IR-only 字段不被 Chat `Clean` / `Detected` 结果短路）；Masked / Detected / Blocked 与还原 map 合并按两视图判定，命中计数按视图分别报告（`hits` / `ir_hits`），不得求和
- native reasoning 的可读字段（`summary` / `content` / 未知字段）必须参与脱敏；仅识别到的 string / `null` `encrypted_content` 在 sidecar 作用域内不扫描，全局 `UNSCANNED_KEYS` 不扩展
- `reject_unsupported` / `reject_unsupported_mode` 保持 `&Value` 签名与 422 消息文本不变
- SSE 流式路径不做 typed 化
- 每个 item 的载荷恰好一次进入 IR：`response.output_item.done` 仅在无 delta 供过该 `output_index` 时作为唯一供给者，否则保持静默
- 流式编码器关闭 item 时必须发完整载荷（`function_call` 带 `call_id` / `name` / `arguments`，`message` 带 `content`，`reasoning` 带 `summary`），终止帧的 `response.output` 不得写死 `[]`
- 已知 Responses bookkeeping 事件解码为空事件而非 `Raw`；`Raw` 只留给无法归类的帧（非 JSON / 顶层 `error` / 无 `type` / 未知 `type`），不得加 catch-all 丢弃
- 原生透传车道对**分隔符切出的完整帧**以 `data:` / `event:` / `:` 开头的必须原样转发（只补 `\n\n` 帧尾），SSE 注释不得被改写为 `data: : …`；其余完整帧仍按裸数据补 `data: ` 前缀；EOF 尾包是例外（原样发出、只补 `\n\n`）
- provider 路径调用 `build_http_client` 时 `timeout: None`（无 client 级 total deadline）；**禁止**为 pool 调优回退 total `.timeout()`

## 测试策略

- `sag-providers/src/openai.rs` — OpenAI 适配器单元测试
- `sag-providers/src/anthropic.rs` — Anthropic 翻译测试（请求构造、响应解析、lenient 降级不丢字段（`parse_anthropic_response_lenient_path_keeps_unmodelled_fields`）、reasoning_effort → thinking 翻译、reasoning_tokens 捕获）
- `sag-providers/src/base.rs` — body_overrides 合并测试
- `sag-providers/src/codec/tool_raw.rs` — 双轨读取 / 展开写入 / `is_dual_layer` 判别式单元测试
- `sag-providers/src/codec/{chat,responses,anthropic}.rs` — 跨 codec 工具字段保真（外来 IR 补/省 `type`、`strict` 落位、出站无伪字段、hosted 丢弃记 loss）；Anthropic 侧断言 `"function"` / `""` 按值省略（含 `function_tool_named_web_search_is_not_hosted` 的扁平 `raw` 期望值）
- `sag-core/src/api/anthropic.rs` / `sag-core/src/api/responses.rs` — DTO 往返（`json!` ↔ typed）、未知字段经 `extra` 保留、未知联合 tag 落 `Unknown`、弃用字段仍可透传
- `sag-providers/src/codec/responses.rs` — native reasoning 回放（`reasoning_item_with_ciphertext_replays_exactly_without_fallback_message` / `reasoning_summary_projection_is_not_reencoded_as_assistant_text` / `reasoning_item_explicit_null_fields_survive_json_replay` / `unmodelled_reasoning_shape_replays_without_loss_snapshot`）、角色化 content part（`mixed_content_text_part_is_role_aware_and_never_an_empty_placeholder`，assistant 用 `output_text` + `refusal`）、非 Responses 目标（chat / anthropic codec 的 `native_only_responses_reasoning_is_not_sent_to_*`）、Anthropic 投影（`responses_reasoning_projection_encodes_as_text_not_thinking`）、dispatch 具名 loss 与 IR-only 隐私（`dispatch_chat_reports_native_reasoning_replay_loss_for_chat_target` / `dispatch_chat_warns_on_ir_only_reasoning_sidecar_when_chat_view_clean`）、router outgoing wire（`native_override_chain.rs::responses_native_reasoning_replays_exactly_{non_stream,stream}`、`responses_native_privacy_{masks,blocks,warns}_sidecar_only_field`、`protocol_matrix.rs::cross_lane_fallback_native_responses_fail_then_chat_translated_ok` / `responses_to_anthropic_fallback_orders_tool_result_before_{encrypted_only,readable}_reasoning` / `responses_ingress_chat_upstream_drops_native_reasoning_with_named_loss`）
- `sag-providers/src/codec/{anthropic,responses}.rs` — typed 化后的 wire 形状断言；无 IR 归宿的 typed 字段经 `decode → ir.raw → encode` 存活（`request_typed_fields_without_ir_home_roundtrip` / `request_typed_echo_fields_roundtrip_through_raw` / `input_message_typed_extras_roundtrip` / `response_typed_fields_without_ir_home_roundtrip`）；`reject_unsupported_keeps_value_layer_messages` 钉住 422 消息与顺序；`tool_choice_allowed_tools_shape_preserved`、`message_item_without_role_defaults_to_user` / `message_item_with_non_string_role_defaults_to_user`、`malformed_values_are_parse_errors_but_unknown_fields_pass`；usage 降级（`usage_degrades_per_field_when_subobject_is_malformed` / `usage_degraded_path_keeps_old_defaults` / `usage_degrades_per_field_when_details_are_ill_typed` / `stream_completed_keeps_usage_when_details_are_ill_typed`）；`parse_faithful` 守护（`tool_use_block_without_input_keeps_wire_shape` / `response_raw_block_without_input_keeps_wire_shape` / `faithful_guard_keeps_well_formed_unions_typed`）
- `sag-dispatch/src/dispatch/chat/tests.rs` — typed happy path、Anthropic / Responses 两处 schema mismatch 的 lenient 降级（含 `decode_anthropic_response_lenient_path_keeps_unmodelled_fields` 钉住降级不丢字段）、200 送达的上游错误体保留在 `raw`
- `sag-providers/src/codec/responses.rs` — translated 合成终点帧按 finish reason 分档（`stream_finish_length_emits_incomplete_with_max_output_tokens` / `stream_finish_content_filter_emits_incomplete_with_content_filter` / `stream_finish_stop_emits_completed_without_incomplete_details`），`stream_finish_terminal_frame_is_shared_by_both_entry_points` 钉两入口（`encode_stream_event` / `stream_encoder`）终点帧字节一致
- `sag-router/tests/{anthropic_messages_ingress,responses_ingress}.rs` — typed 形状不匹配 422（各自信封）、stateful 预检查先于 typed 解析；`responses_ingress_chat_upstream_stream_length_emits_response_incomplete` 钉 translated 整链终点帧（`length` → `response.incomplete` + `incomplete_details.reason = max_output_tokens`）
- `sag-providers/src/codec/responses.rs` — 流式 item 载荷保真与 bookkeeping 不外泄：`output_item_done_carries_function_call_payload`（`done` 带 `arguments` / `call_id` / `name` 且 id 与 `added` 一致）、`response_completed_output_lists_all_items_in_index_order`（终止帧 `output` 按 `output_index` 升序列全）、`output_item_done_supplies_arguments_when_no_deltas`（无 delta 时 `done` 为唯一供给者）、`output_item_done_does_not_duplicate_streamed_deltas`（有 delta 时 `done` 静默）、`stream_roundtrip_encode_then_decode_delivers_arguments_once`（编解码整链 `arguments` 恰好一次）、`known_bookkeeping_events_yield_no_raw`（同一顺序解码器喂全部已知 bookkeeping 帧均为空）、`unknown_event_type_still_surfaces_as_raw`（未知 `type` 仍发 `Raw`）
- `sag-core/src/types.rs` — `normalize_reasoning_effort` 单元测试
- `sag-providers/src/openai.rs` / `sag-providers/src/anthropic.rs` — 原生车道帧包装：`responses_stream_native_preserves_sse_comment_frames` / `messages_stream_native_preserves_sse_comment_frames` 走完整 provider 路径（一次写入的 TCP mock），钉注释独立帧 + CRLF 帧边界 + EOF 尾包原样转发、相邻正常事件不被破坏、EOF 仍发 `Done`，并断言输出不含 `data: :`；`responses_native_frame_drain_ignores_chunk_boundaries` / `messages_native_frame_drain_ignores_chunk_boundaries` 直接喂 `drain_*_native_frames` 逐片字节，确定性地钉跨 chunk 行为（分隔符到达前不发帧、注释跨片不得加 `data: `、裸数据仍补前缀）
- `sag-router/tests/protocol_matrix.rs` — 客户端可见响应体：`anthropic_native_passthrough_preserves_sse_comments` / `responses_native_passthrough_preserves_sse_comments` 断言整条客户端 body 与上游 fixture 逐字节相等，且 ``: keepalive`` / ``: ping`` / ``: OPENAI_PROCESSING`` 各出现一次、不含 `data: :`（下游任一层重包装即红）
- `sag-core/src/http_client.rs` — `pool_connection_constants_match_plan`（钉住 pool 常量）、`pool_options_coexist_with_proxy_and_timeout`（pool 与 proxy/timeout 共存）

## 变更记录
- [0012 Responses reasoning item 原位回放与角色化 content part](changes/0012-responses-reasoning-replay-and-role-aware-content.md)
- [0011 原生流式车道保留 SSE 注释帧](changes/0011-sse-comment-passthrough.md)
- [0010 Responses 流式 item 载荷保真与已知 bookkeeping 帧不外泄](changes/0010-responses-stream-item-payload-fidelity.md)
- [0009 Responses 流式终点帧按 finish reason 区分 `response.incomplete`](changes/0009-responses-incomplete-terminal-event.md)
- [0008 Responses / Anthropic 请求响应体 typed 化（无损透传）](changes/0008-typed-wire-dtos-responses-anthropic.md)
- [0007 跨 codec 工具字段保真（统一 `IrTool.raw` 双层约定）](changes/0007-tool-raw-cross-codec-fidelity.md)
- [0005 共享 HTTP client 连接池 idle 调优（降低 stale 连接复用）](changes/0005-http-client-pool-idle-tuning.md)
- [0004 供应商 role_mappings 编辑入口](changes/0004-role-mappings-editor.md)
- [0002 Anthropic reasoning_effort 翻译](changes/0002-anthropic-reasoning-effort.md)
- [0001 初始化](changes/0001-initial.md)
