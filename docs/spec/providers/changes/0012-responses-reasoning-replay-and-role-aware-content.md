---
created: 2026-12-11
updated: 2026-12-11
type: 修复
---

# 0012 — Responses reasoning item 原位回放与角色化 content part

## 动机

pi-ai 经 SAG 转发到 Responses 上游（Magpie / Zen）时，第二轮请求携带历史中的 reasoning item：

```json
{"type":"reasoning","id":"rs_1","status":"completed","summary":[],"encrypted_content":"…"}
```

SAG 当前把它解码成 `IrContentBlock::Reasoning { text: "" }`，Responses 编码器再把它当作普通 assistant 消息重编码成：

```json
{"type":"message","role":"assistant","content":[{"type":"input_text","text":""},{"type":"output_text","text":""}]}
```

上游因此 400；只有原样回放该 reasoning item 才能通过。根因有三层：

1. **native-only 数据没有归宿**：`encrypted_content`、`id`、`status`、空 `summary`、未知字段无法进入 IR 的文本投影，round-trip 时被丢弃或改写。
2. **assistant 消息的 content part 类型错误**：Responses 的 assistant 输出消息只接受 `output_text` / `refusal`，混排内容还无条件在头部合成一个 `input_text` 空 part。
3. **loss 可见性缺失且记录点错误**：真正发往 Chat / Anthropic 目标时密文被丢弃却无具名 loss；若在入口的 Chat 合成投影里记录，又会让实际走 native Responses 的请求错误地报告 loss。

## 需求变更

[`docs/spec/providers/requirements.md`](../requirements.md) 新增「预期行为 → Responses 请求 reasoning item 回放与角色化 content part」子节，定义：

- Responses ingress 的 `reasoning` input item 以**解析后 JSON 对象**（JSON 语义级，非字节级）原位回放；显式 `null`、空 `summary`、`id` / `status`、`encrypted_content` 与未知字段都保留。
- 非 Responses 目标只保留可读文本投影；密文 / 原生元数据不得进入 Chat / Anthropic 请求、IR 序列化 / loss 快照或 CallLog `loss_summary`；真实丢弃记具名 loss（`value = null`）。注意：既有 opt-in 原始 HTTP 请求体日志（`sag-router/src/middleware/http_log.rs` 的 `debug` 预览 / `trace` 全量）与 provider outgoing body `trace` 在隐私过滤之前，属独立既有行为，不属本变更的保证范围。
- Responses 消息 content part 按角色选型（assistant → `output_text`，其余 → `input_text`），有实际文本才出现 text part。
- 成功 native 往返不产生 loss；加密-only item 不生成空的 assistant 兜底消息。

`requirements.md` 末尾「变更记录」追加本文件回链。

## 代码变更

| 文件 | 变更 |
|------|------|
| [`sag-core/src/api/responses.rs`](../../../../sag-core/src/api/responses.rs) | 新增 request-only `ReasoningInputItem`（typed 视图 + 解析后 JSON 原文）；`InputItem::Reasoning` 改用它，显式 `null` 不再被 typed 重序列化归一化；`OutputItem` / `ReasoningItem` 输出 DTO 不变 |
| [`sag-core/src/ir/request.rs`](../../../../sag-core/src/ir/request.rs) | `IrMessage` 新增 `#[serde(skip)] native_responses_reasoning: Vec<Value>`（客户端 JSON 不可伪造、IR 序列化不带出密文）；`is_native_reasoning_only` / `is_native_reasoning_projection` 与 `IrRequest::native_reasoning_replay_losses()`（具名 loss，`Value::Null`） |
| [`sag-providers/src/codec/responses.rs`](../../../../sag-providers/src/codec/responses.rs) | decode 保存 reasoning 原始 JSON 并只在有可读文本时生成投影；无法 typed 化的 `type:"reasoning"` 对象也原位保存（不再进 loss 快照）；`refusal` content part 仅对 **assistant** 角色保留为独立可表示块（`IrContentBlock::Refusal`；非 assistant 与 instructions 仍归一化为 `Text`，system lift 不丢）。encode 原位发射 native item，跳过纯投影消息（不重复、不合成空消息）；`encode_message_item` 按角色选 text part，混排内容不再插空 `input_text`，assistant refusal 逐字保留 |
| [`sag-providers/src/codec/chat.rs`](../../../../sag-providers/src/codec/chat.rs) | 加密-only 的 native reasoning 消息不再生成空 Chat assistant 轮次（密文不进入 Chat 请求） |
| [`sag-providers/src/codec/anthropic.rs`](../../../../sag-providers/src/codec/anthropic.rs) | 同上：加密-only native reasoning 消息不再生成空 Anthropic 轮次 |
| [`sag-privacy/src/engine.rs`](../../../../sag-privacy/src/engine.rs) | `mask_ir` 新增 `native_responses_reasoning` 遍历：`summary` / `content` / 未知字段照常扫描；仅识别到的 string / `null` `encrypted_content` 作为密文不扫描（不扩展全局 `UNSCANNED_KEYS`），`id` / `type` / `url` 等仍按既有策略跳过 |
| [`sag-dispatch/src/dispatch/chat/mod.rs`](../../../../sag-dispatch/src/dispatch/chat/mod.rs) | 隐私扫描不再受合成 Chat 视图门控：启用模式先扫 Chat，再**无条件**扫实际 IR（`ir: None` 保持既有回退），Blocked / Masked / Detected 与还原 map 按两视图合并判定；计数按视图分别报告（`hits` / `ir_hits`），不求和。native replay loss 在每个**实际**非 Responses 尝试上并入 encode 累积器并 warn（`routes.rs` 的 Chat 合成投影不再报告它，native 路由零 loss）；值恒为 `null` |
| [`sag-providers/src/codec/anthropic.rs`](../../../../sag-providers/src/codec/anthropic.rs) | 带 Responses sidecar 的可读文本投影在 Anthropic 出站编码为普通 `text`（不伪造无签名 `thinking`）；源 Anthropic thinking（无 sidecar）映射不变；缓冲的 `tool_result` 在任何后续 assistant turn 前先 flush 成 user turn（空 summary 与可读 summary 两种投影顺序都正确）；Responses `refusal` 投影为普通 `text` |
| [`sag-providers/src/openai.rs`](../../../../sag-providers/src/openai.rs) | native Responses 既有 `role_mappings` 只作用于 message items（type 缺省或严格 `"message"`；`reasoning` / 其他 typed item 与显式 `null` / 非字符串 `type` 原样保留）；将 assistant 改为非 assistant 时，仅对含 refusal 的 message 内容恢复旧文本形态（纯文本列表 scalar / 混排 `input_text`，其他 part 不动）；未改映射语义与 streaming 路径 |

### 存储与安全边界

`native_responses_reasoning` 是 message 级 sidecar，`#[serde(skip)]`：

- 客户端 Chat / Responses `extra` 反序列化永远填不进来（不可伪造）；
- IR 的 `serde_json` 序列化（日志 / 测试快照）不包含密文；
- 只有 Responses 编码器消费它；Chat / Anthropic 编码器忽略字段（只消费 `content` 上的文本投影），由 dispatch 记录 loss。

### 日志边界

本变更保证的是 **IR 序列化 / loss 快照**：`native_responses_reasoning` 带 `#[serde(skip)]`，loss 条目 `value = null`，`CallLog.loss_summary` 不含密文。以下既有日志路径**不受**本变更影响，也不在保证范围内：

- `sag-router/src/middleware/http_log.rs` 的 opt-in `debug` 请求体预览与 `trace` 全量 body（发生在隐私过滤之前）；
- `sag-providers/src/base.rs` 的 opt-in provider outgoing body `trace`。

开启这些 debug/trace 日志仍可能打印原始密文——这是独立于本变更的既有运维选择，修改 middleware 不在本切片范围内。

decode 对每个 `reasoning` input item 生成一条 assistant 消息：`content` 仅在有可读文本（`summary[].text` + 未建模 `content[].text`）时是 `IrContentBlock::Reasoning`，`native_responses_reasoning` 恒保存解析后 JSON。encode 按历史顺序先发射 native item；若该消息只剩投影（`is_native_reasoning_projection`）则 `continue`，因此不会重复下发文本，也不会生成 `content: [{…""}]` 的兜底消息。工具调用在同一 IR 消息上时，只有在没有 native item 时才合成 `summary` reasoning item（保留旧行为），native item 原位在前。

### 目标边界与 loss

- 目标协议 = Responses（native 车道）→ 原位回放，成功往返无 loss。
- 目标协议 = Chat / Anthropic → 密文与原生元数据丢弃；dispatch 在实际 attempt 上记录
  `messages[i].native_responses_reasoning[j]:unsupported_by_target`，`value = null`（不把密文写进 `loss_summary` / IR 序列化 / loss 快照）。
- 入口 `routes.rs` 的 Chat 合成投影（供路由 / 会话 / 预览）不记录 replay loss：此时车道未知，若记录会让 native 路由也报 loss。UI 预览取首条 user 文本，不读取该 sidecar。

## 测试

- `sag-core/src/ir/request.rs::native_reasoning_sidecar_is_not_forgeable_and_yields_named_loss` — sidecar 不被序列化、客户端 JSON 无法注入、loss 路径具名且值为 `null`。
- `sag-providers/src/codec/responses.rs::reasoning_item_with_ciphertext_replays_exactly_without_fallback_message` — 空 `summary` + 密文 item 原位 JSON 级回放、输入顺序保持、无空 assistant 兜底、native encode 无 loss。
- `…::reasoning_summary_projection_is_not_reencoded_as_assistant_text` — 可读投影保留给外协议但不重复成 assistant `output_text`。
- `…::reasoning_item_explicit_null_fields_survive_json_replay` — 显式 `null` 已知/未知字段不被归一化。
- `…::unmodelled_reasoning_shape_replays_without_loss_snapshot` — typed DTO 无法建模的 reasoning 对象仍回放，且不产生含密文的 loss 快照。
- `…::mixed_content_text_part_is_role_aware_and_never_an_empty_placeholder` — 从 typed Responses JSON 解码：assistant 有效混排（`output_text` + `refusal`）与 refusal-only；user/developer 的 refusal + 图片归一化为 `input_text` + image，system 消息与顶层 instructions 的 refusal 与 text 一起 lift 成 scalar（无 loss）；同时断言 assistant refusal 在 native wire 逐字保留、Chat / Anthropic 只得到普通 text；不把既有的 assistant-media 透传描述为已修复。
- `sag-providers/src/openai.rs::demote_refusal_parts_uses_input_text_and_keeps_unrelated_parts` — role-mapping 降级 helper 的混排/纯文本两种形态；router `responses_native_role_mapping_demotes_assistant_refusal_parts` 在真实 native wire 上验证 assistant→user 映射后 message 的 refusal-bearing 列表回 scalar、无 output-only part，同时不参与映射的 opaque `reasoning` item（`role` / `content` / 密文 / 未知字段）逐值保持不变。
- `sag-privacy/src/engine.rs::mask_ir_scans_readable_native_reasoning_but_keeps_ciphertext_opaque` — summary / 未建模字段 / 未知字段被脱敏，识别到的密文不扫描。
- `sag-dispatch/src/dispatch/chat/tests.rs::dispatch_chat_warns_on_ir_only_reasoning_sidecar_when_chat_view_clean` — 合成 Chat 视图为 Clean 时，IR-only sidecar 字段仍产生恰好一条 warn，且 warn 不含明文。
- `sag-providers/src/codec/chat.rs::native_only_responses_reasoning_is_not_sent_to_chat`、`…/anthropic.rs::native_only_responses_reasoning_is_not_sent_to_anthropic` — 非 Responses 目标无空轮次、无密文；`anthropic.rs::responses_reasoning_projection_encodes_as_text_not_thinking` — 非空 summary 在 Anthropic wire 上是普通 `text`（无 `thinking`、无密文）。
- `sag-dispatch/src/dispatch/chat/tests.rs::dispatch_chat_reports_native_reasoning_replay_loss_for_chat_target` — 实际 Chat attempt 的 CallLog `loss_summary` 带具名 loss 且不含密文。
- `sag-router/tests/native_override_chain.rs::responses_native_reasoning_replays_exactly_{non_stream,stream}` — 真实 outgoing wire：route alias 重写后 reasoning item 原位 JSON-exact、无空占位、native 请求 CallLog 无 loss；non-stream 同时带 body_overrides / strip_fields / model_strip_fields / target extra，证明 override 链仍生效。
- `sag-router/tests/native_override_chain.rs::responses_native_privacy_{masks,blocks,warns}_sidecar_only_field` — 真实 native Responses wire：sidecar-only PII 在 Mask 下被替换（密文不变）、Block 下 400 且无上游调用、Warn 下转发原文并记录 warn（含 `email=1`，不含明文）。
- `sag-router/tests/protocol_matrix.rs::cross_lane_fallback_native_responses_fail_then_chat_translated_ok` — 同一 fixture 覆盖真实 fallback：native 尝试不加 replay loss，Chat 回退 wire 无密文 / 无空 assistant，CallLog 恰好一条具名 loss（`1 entries`，无密文快照）。
- `sag-router/tests/protocol_matrix.rs::responses_to_anthropic_fallback_orders_tool_result_before_{encrypted_only,readable}_reasoning` — 真实 HTTP fallback（native Responses 失败 → Anthropic 接续）：`function_call_output` 的 `tool_result` 在空 summary / 可读 summary 两种情况下都排在同 `call_id` 的 `tool_use` 之后、assistant 续写之前；model 重写、恰好一条具名 loss、wire / loss 均无密文。
- `sag-router/tests/protocol_matrix.rs::responses_ingress_chat_upstream_drops_native_reasoning_with_named_loss` — 真实 outgoing Chat wire 无密文 / 无空 assistant 轮次，CallLog 具名 loss 且无密文快照。
