---
created: 2026-12-14
updated: 2026-12-14
type: 修复
---

# 0017 — 新建供应商弹框：全 tab 校验、错误定位与保存中的关闭守卫

## 动机

`ProviderAddForm` 有五个互不相同的用户体验缺陷，共同点是「界面上看不见、但提交结果与用户预期不同」：

1. **校验随 tab 一起消失**：`ApisEditor` 只在 APIs tab 激活时挂载，而 `apisEditor.value?.validate()` 是可选调用。用户从未打开 APIs（或切到模型 tab）时校验被整体跳过，一个 `apis: {}` / `apis.chat_completions.base_url = ""` 的 provider 直接 `POST /api/providers`（实测：全新基础 tab 填名 + key 提交 → `"apis":{}` 落库；在 APIs tab 同一草稿被拦，切到模型 tab 后 `base_url:""` 被提交）。
2. **草稿随 tab 一起销毁**：reka Tabs 默认卸载非激活面板，切走再切回时 `ApisEditor` 从**已反序列化**的 `apis` catalog 重建草稿——非法 `model_overrides` JSON 在 `draftsToCatalog` 里已被丢弃，回切即永久丢失用户的原始输入。
3. **错误不可见**：名称校验失败只写 `FieldError`，而用户可能正停在模型 tab；错误横幅与字段都在别处，界面上没有任何反应。
4. **Remove Key 会提交整个表单**：`ApiKeyEditor` 的删除按钮没写 `type`，默认 `type=submit`，点一下删除 key 就触发 `form.handleSubmit()`（空表单的表现是「名称不能为空」突然出现）。`ApiKeyEditor` 被新建与编辑两个表单共用，修复点因此放在该组件本身。
5. **保存中可被关闭 / 可重复提交**：`adding` 期间只禁用了 Cancel 与提交按钮，Escape / 遮罩点击 / 关闭图标仍能关闭弹框（桌面），移动端抽屉还能下拉 / 遮罩关闭；3 秒后才返回的失败只能 toast，错误与草稿都已随组件销毁而不可见。同时连续触发两次提交会发两个 POST。
6. **隐式提交与越界 / 半截超时仍能落到后端**：表单子树里的 `KvEditor` 行删除、`ModelManager` 的测试模型 / 创建路由 / 删除模型按钮同样没写 `type`，在**有效草稿**上点它们会顺带提交整表单（provider 直接落库并关闭弹框）；超时字段的客户端判据只是「非负有限数」，后端要的是 `u64` 且拒绝 `0`——可见输入框有原生 `step` 兜住 `1.5`，一旦把高级块**折叠**（输入框随 `v-if` 卸载），同一草稿就能把 `1.5` 提交出去；基础 tab 的负数连原生校验都不拦（没有 `min`）。更隐蔽的是 `type=number` 对半截输入（`1e`）只暴露空 `.value`：草稿当场被当成「未填」，折叠高级块后连原生 `badInput` 状态一起消失，于是表单「看起来合法」地提交并丢掉用户刚敲的内容。
7. **401 与普通失败的语义不同**：普通失败能保留草稿，而 401 走 `stores/providers.ts` → `handle401()` → 清连接 + 跳 `/connect?reason=expired`，表单随页面卸载丢弃草稿。这是既有安全边界，本次不改，但文档必须把两者分开写。
8. **320/375px 基础 tab 横向溢出**：`grid-cols-2` 在抽屉宽度下把「超时时间（秒）」标签 + `w-24` 输入挤成 396px 滚动宽度（右边缘到 404px），超出视口 29px。

## 需求变更

- **新增**「新建供应商弹框的校验、错误定位与保存锁定」条目（requirements.md「Provider 管理」）：校验与当前 tab 无关、错误必须切到相关 tab 并聚焦控件/横幅、移除 key 不提交、保存中封锁全部关闭路径、320/375px 无横向滚动、桌面两列保持。
- **新增**「超时字段按后端 `u64` 契约校验（与控件是否可见/折叠无关）」「新建表单内非提交动作按钮只做自身动作」两条行为，并把「保存失败保留草稿」限定为**普通失败（连接仍有效）**；401 明确保留既有 `handle401()`（清连接 + 跳 `/connect?reason=expired`）与草稿丢弃，不做跨 reauth 恢复、不持久化 draft / api_keys。
- 修正既有「添加：`ProviderAddForm` 组件，根据 provider_type 动态展示不同表单字段」的过期描述：新建表单不再随 `provider_type` 变形，字段由 `apis` 目录（`ApisEditor` 声明的 section）驱动。

## 代码变更

| 文件 | 变更 |
|------|------|
| [`sag-ui/src/components/providers/ProviderAddForm.vue`](../../../../sag-ui/src/components/providers/ProviderAddForm.vue) | 基础 tab 的 `timeout_secs` 改为 `useForm` 里的**原始字符串** + `type=text` / `inputmode=numeric` 输入框（`1e` 这类半截文本原样保留）；`onSubmit` 用 `isValidTimeoutSecs()` 校验，非法时切回基础 tab 并聚焦 `#timeout_secs`；payload 走 `timeoutSecsValue()`；表单内已无 `type=number`，`@invalid.capture` / `onNativeInvalid` 整套原生揭示逻辑随之删除。Tabs 改为受控 `v-model="activeTab"` + `:unmount-on-hide="false"` + `force-mount` / `data-[state=inactive]:hidden`（面板常驻、显隐是类切换，一次 `nextTick` 即可聚焦）；`onSubmit` 顺序执行名称 → key → `ApisEditor.validate()` → body-overrides JSON，每类失败都 `revealAndFocus(tab, …)`（失败兜底聚焦 `role=alert` 横幅）；`onSubmitInvalid` 处理 TanStack 侧名称校验；`@invalid.capture` 把原生约束校验（`type=number` 的 `step` 不匹配）改判为「揭示所属 tab 并在可见控件上 `reportValidity()`」，只认一次校验中的**第一个** invalid 控件；`handleSubmit` 加 `adding` 重入闸；保存中禁用 X（`show-close-button`）、`escape-key-down` / `pointer-down-outside` / `interact-outside` 一律 `preventDefault`、移动端 `dismissible=false`、`onOpenChange` 兜底；基础 tab 网格改 `grid-cols-1 sm:grid-cols-2` |
| [`sag-ui/src/components/providers/ApisEditor.vue`](../../../../sag-ui/src/components/providers/ApisEditor.vue) | 新增 `rawTimeoutInputs` prop（默认 false）：新建表单传入时三个超时输入渲染为 `type=text` + `inputmode=numeric`，编辑表单保持 `type=number`（编辑流程与整目录回写行为不变）；新增 `focusFirstInvalid()`——`validate()` 返回 `firstSectionProblem()?.message`、`focusFirstInvalid()` 用同一个 problem 的 `id`（缺 `base_url` → 该 section 的 Base URL；JSON / 三个超时字段 → 先展开该 section 的「高级」再聚焦 `#timeout-<uid>` 等控件；无 section → `#api-kind-select`；多协议缺 fallback → 第一个协议 radio），两者不会指向不同字段——并与 `validate` 一起 `defineExpose`；超时判据换成 `lib/provider-timeout.ts`；`SelectTrigger` 补 `id="api-kind-select"` |
| [`sag-ui/src/composables/useProviderProbe.ts`](../../../../sag-ui/src/composables/useProviderProbe.ts) | `apisEditor` 的模板 ref 类型提为具名 `ApisEditorHandle`（`validate` + `focusFirstInvalid`），两个表单共享 |
| [`sag-ui/src/components/ApiKeyEditor.vue`](../../../../sag-ui/src/components/ApiKeyEditor.vue) | 删除按钮补 `type="button"`（不再触发所在 `<form>` 提交）；新增 `focusFirstKey()` 并 `defineExpose` |
| [`sag-ui/src/components/KvEditor.vue`](../../../../sag-ui/src/components/KvEditor.vue) | 行删除按钮补 `type="button"`（header / body override / role mapping / model override 四种编辑器共用，新建表单内不再隐式提交） |
| [`sag-ui/src/components/ModelManager.vue`](../../../../sag-ui/src/components/ModelManager.vue) | 模型测试、创建路由、删除模型三颗行内按钮补 `type="button"`（快捷建路由仍只叠开自己的确认弹框，不关闭新建弹框） |
| [`sag-ui/src/lib/provider-timeout.ts`](../../../../sag-ui/src/lib/provider-timeout.ts) | 新增 `*_timeout_secs` 唯一判据：`parseTimeoutSecs`（空 = unset；否则原文经 `Number()` 投影后必须是 `> 0`、`≤ Number.MAX_SAFE_INTEGER` 的整数，故 `30` / `1e3` / ` 30 ` 合法，`1e` / `1.5` / `-1` / `0` / `30s` 非法——与既有投影同源）/ `isValidTimeoutSecs` / `timeoutSecsValue` |
| [`sag-ui/src/lib/provider-timeout.test.ts`](../../../../sag-ui/src/lib/provider-timeout.test.ts) | 新增 node test 用例：空 / 空白 = unset；`30`、` 30 `、`1e3`（= `1000`）、`0x10`（= `16`）合法且投影值精确；`1e`、`1e-`、`1.5`、`-1`、`0`、`30s`、`--1`、`Infinity`、`9007199254740993` 全部 invalid；数字入参 `NaN` / `Infinity` / `2^53` 同理；`timeoutSecsValue` 只回传合法值 |
| [`sag-ui/src/components/providers/ProviderBasicFields.vue`](../../../../sag-ui/src/components/providers/ProviderBasicFields.vue) | 透出 `focusFirstApiKey()`（key 输入框在 Basic tab，由 `ApiKeyEditor` 拥有） |

## 测试

仓库无组件级自动化（`sag-ui` 只有 node 纯逻辑单测，无 jsdom / `@vue/test-utils`），因此本变更的回归证据是**可复现的浏览器用例**：本地 Vite（`vite --host 127.0.0.1 --strictPort`）+ 独立 `python3` `ThreadingHTTPServer` 假网关（JSON + CORS、逐请求写日志，`post_mode` / `post_delay` 两个文件旋钮控制成功 / 失败 / 延迟），隔离会话预置 `localStorage.sag-connection` 指向假网关，界面语言 zh。全部用「POST 计数 + 当前 tab + `document.activeElement` + 面板 `scrollWidth`」断言，不涉及真实网关 / 配置 / 凭据。

| 场景 | 断言 |
|------|------|
| 全新表单（基础 tab，只填名称 + key，从未打开 APIs）提交 | 0 个 POST；停在 APIs tab；横幅「至少需要一个 API section」；焦点 `#api-kind-select` |
| Chat Completions section 的 Base URL 留空，停在模型 tab 提交 | 0 个 POST；切到 APIs；焦点该 section 的 `#base-url-<uid>` |
| 非法 `model_overrides` JSON（`{"max_tokens":`），切到模型 tab 再提交 | 0 个 POST；切到 APIs；该 section「高级」自动展开、内联错误可见；焦点 Base URL；**原始文本逐字保留**（切换 tab 前后对比 DOM 值） |
| 名称为空、停在模型 tab 提交 | 0 个 POST；切到基础 tab；焦点 `#name`；`aria-invalid=true`；`FieldError` 文本可见 |
| 空表单点击 key 行的删除按钮 | 0 个 POST；无「名称不能为空」；key 行按既有语义重置为空行 |
| 慢速保存（3s）期间按 Escape / 派发遮罩 `pointerdown`（桌面 Dialog 与 375px Drawer 各一轮） | 弹框保持打开、草稿在；Cancel 与提交按钮 `disabled`、X 图标消失；桌面遮罩 / Escape 均被 `preventDefault`（同一路径在空闲态正常关闭，作为对照） |
| 上述保存最终返回 400 | 弹框仍在，横幅显示后端原文，控件恢复（Cancel 可用、X 回归），名称 / key / section 草稿保留 |
| 同一 tick 连发 3 次 `requestSubmit()` | 恰好 1 个 POST |
| 两个 section 的超时输入为 `1.5`（隐藏 tab 内的原生 `step` 不匹配）停在模型 tab 提交 | 0 个 POST；切到 APIs；焦点为**第一个**不匹配控件；原始值为 `1.5`（未改写） |
| 基础 tab 超时 `1.5`、停在模型 tab 提交 | 切到基础 tab，焦点 `#timeout_secs`；原生校验消息被重新播报；横幅里的上一轮 JS 错误被清掉 |
| 有效草稿上点模型测试 / 创建路由 / 删除模型 / 删除 KV 行 | 各自只做自己的事（`POST /api/model/test`、叠一层「创建路由」弹框、行消失、KV 行消失）；`POST /api/providers` 计数均为 0，新建弹框与草稿保持 |
| 基础 tab 超时 `-1`（原生 `min` 不存在，浏览器不拦），停在模型 tab 提交 | 0 个 POST；切到基础 tab；焦点 `#timeout_secs`；横幅「超时时间必须是正整数（秒）」；原值保留 |
| section 的 `timeout_secs` 填 `1e`（半截输入）后**折叠**高级块（输入框卸载、`form.checkValidity()` 为 true），停在模型 tab 提交 | 假网关请求日志为空（零请求）；切到 APIs；高级块自动展开；焦点 `#timeout-<uid>`；横幅「…timeout 必须是正整数（秒）」；原值 `1e` 逐字保留 |
| 基础 tab 超时填 `1e`，停在模型 tab 提交 | 零请求；切到基础 tab；焦点 `#timeout_secs`；横幅「超时时间必须是正整数（秒）」；原值 `1e` 保留 |
| 编辑表单：section 超时输入 `1e3` 后切走 APIs（`ApisEditor` 卸载）再保存 | `PUT /api/providers` 的 `apis.chat_completions.timeout_secs` 为 `1000`（既有整目录回写行为，不静默清空覆盖值） |
| 新建表单填写合法指数超时 `1e3` + 基础 `600` | 一次 `POST`，payload 为 `timeout_secs: 600` 与 `apis.chat_completions.timeout_secs: 1000`；弹框正常关闭 |
| 保存返回 401 | 走既有安全边界：跳 `/connect?reason=expired`、`localStorage` 连接被清除、弹框与草稿丢弃（**不**做跨 reauth 恢复） |
| 375px / 320px 基础 tab | 面板 `scrollWidth == clientWidth`（359 / 304）、最右控件 367 / 312 ≤ 视口（修复前 396 / 404px） |
| 640px（本表单的 Dialog 断点） | 仍是 Dialog（非抽屉），基础 tab 仍为两列（263px × 2），面板无横向溢出 |
