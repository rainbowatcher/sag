---
created: 2026-12-14
updated: 2026-12-14
type: 功能
---

# 0018 — 模型快捷建路由：未保存 Provider 的「保存并继续」与保存后继续确认

## 动机

模型行的「创建路由」入口假设目标 provider 已持久化：`ModelManager` 的 `confirmCreateRoute()` 直接把 `props.providerName` 写进 `POST /api/routes`，而 `props.providerName` 在**新建**表单里是草稿名称、在**编辑**表单里是持久化名称但模型可能只存在于草稿。后端 `sag-admin/src/admin_routes.rs` 的 `validate_targets`（`:138-168`）只认配置：provider 不存在 → `400 provider '<x>' not found`；provider 的 `enabled_models` 非空且不含该模型 → `400 model '<m>' is not in provider ... enabled_models`；`enabled_models` 为空表示不限制，任何模型都能直接建路由（无需写配置）。

于是三种入口的实际行为是错的或不可达的：

1. **新建表单**：路由入口只在 `providerName` 非空时渲染（`v-if="providerName"`），填名字之前根本没有入口；即使渲染出来，点它也会用尚未保存的草稿名去 POST → 必然 400，且错误只在 toast 里，用户不知道「要先保存」。
2. **编辑表单**：`enabled_models` 的修改是草稿，只有保存后才进配置。对受限 provider 给草稿模型建路由同样必然 400；对不限制的 provider（`enabled_models` 为空）或已在持久化列表里的模型则会白白多写一次配置。
3. **保存后继续**：保存成功会关闭整个弹框（Add → `emit("created")`；Edit → `emit("updated")`，`ProviderList` 随即卸载表单），嵌套在表单里的路由确认弹框一起消失，所以「先保存再建路由」这条路径在 UI 上不存在。

## 需求变更

- **新增**「模型快捷建路由的保存门禁与保存后继续」条目（requirements.md「Provider 管理」）：
  - 资格判据只看**已持久化**的 provider（保存名称 + 已保存的 `enabled_models`）与所点模型：provider 未持久化 → 需要保存；`enabled_models` 为空 → 不需要保存（草稿模型也能直接建路由）；非空且包含该模型 → 不需要保存；非空且不含 → 需要保存。判据不得取草稿名称，也不得从 `store.providers` 反推（列表带 `?apis=` 服务端过滤，可能不含该 provider）。
  - 需要保存时，入口先显示**就地**的显式确认（标题 + 上下文说明 + 取消 / 「保存并继续」），不立即保存、不发任何请求；确认后该提示先移除，再走**与页脚按钮完全相同**的校验/保存；保存成功后才打开既有的路由确认弹框（用保存成功的 provider 名称与所选模型预填路由名），路由仍要用户最终确认才 `POST /api/routes`。
  - 保存失败（校验 / 400 / 409 / 网络）：保留原表单、草稿与错误（401 沿用既有 `handle401()` 边界），不建路由、不自动重试保存。
  - 保存成功但路由失败：停留在路由确认弹框、保留已填名称，重试只重发路由请求，不再保存 provider。
  - 保存意图只属于该次尝试：取消、校验失败、保存失败、之后的普通保存、同一 tick 的连点都不会延续上一次意图。
  - 新建时名称为空或与既有 provider 重名不触发任何路由请求，由常规校验 / 后端 409 给出可见错误（不通过草稿名猜测 provider 是否存在）。
  - 路由确认弹框放在 `ProviderList`（与 provider 弹框平级），保存后关闭 provider 表单再打开它，不依赖列表重新拉取/过滤结果；直接可建（无需保存）时仍由 `ModelManager` 就地叠开，取消/成功后编辑草稿保持。
- **修改**既有「新建表单内可达的非提交动作按钮只执行自身动作」：从模型快捷建路由不再总是「只叠开确认弹框」，需要保存时会先出现就地确认（仍不提交表单、不产生 `POST /api/providers`）。
- **修改**既有「Models 列表中的 Create route 快捷建单：确认弹框」：补充保存门禁与保存后继续的形态（移动端仍是抽屉，保存后只剩一层抽屉）。

## 代码变更

| 文件 | 变更 |
|------|------|
| [`sag-ui/src/lib/quickRoute.ts`](../../../sag-ui/src/lib/quickRoute.ts) | 新增纯判据：`routeNeedsProviderSave(persisted, model)`（`null`/空名 → 需保存；`enabledModels` 为空 → 不需要；否则按是否包含判断）、`defaultRouteName(provider, model)`；类型 `PersistedRouteProvider` / `QuickRouteTarget` |
| [`sag-ui/src/lib/quickRoute.test.ts`](../../../sag-ui/src/lib/quickRoute.test.ts) | 新增 node test：未持久化 / 空名、不限制 provider 的草稿模型、受限 provider 的命中与未命中、持久化列表才是 oracle、默认路由名 |
| [`sag-ui/src/components/providers/QuickRouteDialog.vue`](../../../sag-ui/src/components/providers/QuickRouteDialog.vue) | 从 `ModelManager` 抽出的路由确认弹框（Dialog/Drawer 双轨、`open` 受控、打开时按 `defaultRouteName` 预填、`routes` 为空时拉取、重名提示、失败只 toast 并保留名称）；`confirmCreateRoute()` 增加 `creatingRoute` 重入闸，同一 tick 连点只发一个 `POST /api/routes`；待定 POST 期间封锁 Escape / 遮罩 / 关闭图标 / 抽屉拖拽（`createRoute` 失败时旧结果不得关掉新弹框），目标在 `await` 前固定 |
| [`sag-ui/src/components/ModelManager.vue`](../../../sag-ui/src/components/ModelManager.vue) | 新增 `persistedProvider` prop 与 `saveAndContinue` emit；路由入口改为**总是渲染**（填名字前也可用），点击时按 `routeNeedsProviderSave` 分流：直接可建 → 打开 `QuickRouteDialog`；需要保存 → 显示就地提示（`role="alertdialog"`，取消 / 保存并继续，Escape 取消，打开时聚焦确认按钮），确认时先清掉提示再 emit，让父级校验结果可见；被提示的模型不在 `enabledModels` 里时提示自动消失，确认时再验一次成员资格；`disabled` 扩展到模型输入 / 添加 / 删除 / 快捷路由 / combobox（保存期间锁定）；路由确认弹框改为复用 `QuickRouteDialog`（删除本地实现） |
| [`sag-ui/src/components/providers/ProviderModelsTab.vue`](../../../sag-ui/src/components/providers/ProviderModelsTab.vue) | 透传 `persistedProvider` / `disabled` prop 与 `saveAndContinue` emit |
| [`sag-ui/src/components/providers/ProviderAddForm.vue`](../../../sag-ui/src/components/providers/ProviderAddForm.vue) | 新增 `continueRoute` emit 与单次 `routeIntent`（`onSubmit` 开头即取走、`onSubmitInvalid` / `finally` 清空）；`handleSubmit` 拆出可复用的 `submitForm()`，`onSaveAndContinue(model)` 设置意图前验一次成员资格并走同一个提交；`await` 前取 `savedName` / `savedModels` 快照，payload 与保存后的资格复判都用快照（目标必须仍在快照内）；保存期间向模型 tab 传 `disabled` |
| [`sag-ui/src/components/providers/ProviderEditForm.vue`](../../../sag-ui/src/components/providers/ProviderEditForm.vue) | 新增 `continueRoute` emit、`routeIntent` 与 `onSaveAndContinue`；`handleSubmit` 加 `saving` 重入闸、在 `await` 前取 `savedModels` 快照并用于 payload / 后置资格（目标必须仍在快照内）；`saving` 期间与 Add 的 `adding` 同构地封锁 Escape / 遮罩 / 关闭图标 / 抽屉拖拽；四个 tab 改 `:unmount-on-hide="false"` + `force-mount` + `data-[state=inactive]:hidden`（基础 tab 内容包一层 grid div），使模型 tab 上的上下文保存仍能调用 `ApisEditor.validate()` 并保留 API 草稿；基础 `timeout_secs` 改原文输入 + `timeoutSecsValue`（空 / 畸形不发 `PUT`，`1e3` → `1000`），并为 `ApisEditor` 开启 `raw-timeout-inputs`；模型 tab 传 `provider.name` + `provider.enabled_models` 与 `disabled` |
| [`sag-ui/src/components/providers/ProviderList.vue`](../../../sag-ui/src/components/providers/ProviderList.vue) | 保存后继续的落点：`routeTarget` + 平级的 `QuickRouteDialog`；Add/Edit 的 `continueRoute` 先关表单（`showAdd=false` / `editingProvider=null`）再打开确认弹框，列表刷新不阻塞弹框 |
| [`sag-ui/src/lib/i18n/en.ts`](../../../sag-ui/src/lib/i18n/en.ts) / [`sag-ui/src/lib/i18n/zh.ts`](../../../sag-ui/src/lib/i18n/zh.ts) | 新增 `providers.models.createRouteHintDraft` / `routeNeedsSaveTitle` / `routeNeedsSaveDesc` / `routeNeedsSaveDescUnsaved` / `saveAndContinue` |

## 测试

仓库仍无组件级自动化（`sag-ui` 只有 node 纯逻辑单测，无 jsdom / `@vue/test-utils`），资格判据的回归由 `quickRoute.test.ts` 覆盖，交互部分是可复现的浏览器用例：本地 Vite（`vite --host 127.0.0.1 --port 5179 --strictPort`）+ 独立 `python3` `ThreadingHTTPServer` 假网关（JSON + CORS、逐请求日志、`post_mode` / `put_mode` / `route_mode` 三个文件旋钮控制成功 / 失败 / 延迟、`/seed` 预置 provider、重名返回 409），隔离会话 `localStorage.sag-connection` 只指向假网关，界面语言 zh。断言全部用「假网关请求行计数 + DOM 存在性 + 输入框值」，不涉及真实网关 / 配置 / 凭据。

| 场景 | 断言 |
|------|------|
| 新建表单、名称为空、模型 tab 点快捷路由 | 出现就地提示（「需先保存 Provider」+ 未保存说明），焦点在「保存并继续」；`POST /api/providers` 与 `POST /api/routes` 均为 0 |
| 上述提示点「取消」 | 提示消失，写请求仍为 0 |
| 再点「保存并继续」而名称为空 | 提示消失、切回基础 tab、焦点 `#name`、`aria-invalid=true`、错误文案可见；写请求仍为 0 |
| 保存返回 400（`post_mode=fail`） | 恰好 1 个 `POST /api/providers`；弹框仍开、名称 / key / Base URL / 模型草稿保留、横幅显示后端原文；`POST /api/routes` 为 0、无路由弹框 |
| 改为成功后再点路由 → 「保存并继续」 | 再多 1 个 `POST /api/providers`；**新建弹框关闭**、只剩路由确认弹框且路由名预填 `newprov/draft-model`、`POST /api/routes` 仍为 0 |
| 路由确认里同一 tick 双击「确认」 | 恰好 1 个 `POST /api/routes`，body 为 `{provider:'newprov', real_model:'draft-model', priority:0}`，弹框关闭 |
| 新建时用已存在的 provider 名 + 模型 tab 快捷路由 | 1 个 `POST /api/providers` 返回 409；0 个路由请求；弹框与名称保留、无路由弹框 |
| 普通「创建供应商」保存（无上下文意图） | 1 个 `POST /api/providers`、弹框关闭、无路由弹框、`POST /api/routes` 为 0 |
| 编辑不限制 provider（`enabled_models: []`）时给草稿模型点快捷路由 | 直接打开路由确认（无提示、无写请求），路由名 `unrestricted/draft-only-u`；取消后编辑弹框与草稿模型仍在 |
| 路由请求失败（`route_mode=fail`）后再试 | 路由弹框保留、名称保留、toast 显示后端原文；provider 写请求为 0；改回成功后点击只发 1 个路由请求 |
| 编辑受限 provider（`enabled_models: ["saved-model"]`）点已持久化模型的路由 | 直接打开路由确认（无提示、0 个写请求），证明已保存模型无需再保存 |
| 同一编辑会话里把 Base URL 清空后停在模型 tab 点草稿模型的路由 → 「保存并继续」 | 0 个 `PUT /api/providers`；横幅显示 `base_url 不能为空`；表单保留且隐藏面板里的 `base_url` 仍为空（草稿未丢） |
| 恢复 Base URL 后再「保存并继续」 | 恰好 1 个 `PUT /api/providers`（`enabled_models: ["saved-model","draft-only-r"]`），编辑弹框关闭、路由确认预填 `restricted/draft-only-r`，`POST /api/routes` 为 0；手动确认后 1 个路由请求 |
| 375px：新建表单 → 模型 tab → 快捷路由 → 「保存并继续」 | 表单是抽屉；提示无横向溢出（`scrollWidth == clientWidth`）；保存成功后新建抽屉关闭、路由确认是**一层**抽屉（`[data-slot=drawer-content]` 为 1）、无 Dialog、预填 `mobileprov/m-draft`、0 个路由请求 |
| 375px：编辑受限 provider 后点已持久化模型的路由 | 仍为抽屉套抽屉（2 层 `drawer-content`），预填 `restricted/saved-model`，0 个写请求 |
| 同一 tick 双击就地提示的「保存并继续」 | 恰好 1 个 `POST /api/providers`，随后路由确认打开（`rapidprov/r-model`） |
| 就地提示上按 Escape | 提示消失、新建弹框仍在、写请求为 0 |

## 评审返工（第二轮）

首轮评审指出四处「异步窗口」与一处「隐藏控件」缺陷，连同实测复现一起修掉：

1. **编辑表单的待定保存不再可被关闭**：`ProviderEditForm` 原先只禁用页脚按钮，Escape / 遮罩 / 关闭图标 / 抽屉拖拽仍能卸载组件，延迟 `PUT` 的失败只能 toast，草稿与可重试的错误一起丢失。现与 `ProviderAddForm` 的 `adding` 同构：`saving` 期间 `dismissible=false`（移动端）、隐藏关闭图标、`escape-key-down` / `pointer-down-outside` / `interact-outside` 一律 `preventDefault`、`onOpenChange(false)` 直接返回，`finally` 恢复；普通保存与「保存并继续」共用同一个 `handleSubmit`，因此两条入口受同一保护。
2. **路由确认的待定 POST 独占它自己的弹框**：`ProviderList` 持有的 `QuickRouteDialog` 在 `creatingRoute` 期间同样封锁全部关闭路径，并在 `await` 前固定 provider / model。此前可关掉在飞弹框、再开另一个确认，旧请求成功时的无条件 `update:open(false)` 会把新弹框关掉；现在旧结果不可能落到新弹框上（失败也只 toast 到同一个仍打开的弹框）。
3. **被删除的候选会取消就地确认**：`ModelManager` 监听 `enabledModels`，被提示的模型消失（行内删除或 combobox 取消勾选）时清掉 `pendingSaveModel`；`confirmSaveAndContinue()` 与父表单的 `onSaveAndContinue()` 各自再验一次勾选集合。这样「先删掉再确认」与「同一 tick 删除 + 确认」都不会保存、更不会借空 allowlist（后端视为不限制）为已删除的模型建路由。
4. **保存快照先于 `await` 且待定期间锁定模型控件**：两个表单在请求前取 `savedName` / `savedModels = [...enabledModels]` 快照，payload 与保存后的资格复判都用这份快照（Edit 未改动列表时即持久化列表的副本），目标必须仍在快照内；同时 `adding` / `saving` 期间把 `disabled` 传给模型 tab，禁用模型输入、添加 / 删除 / 快捷路由按钮与 combobox。刷新列表或用户操作都不会再让「发出去的列表」与「复判用的草稿」分叉。
5. **编辑表单也使用无损超时输入**：`ApisEditor` 的 `rawTimeoutInputs` 由 Add 与 Edit 同时开启，Edit 的基础 `timeout_secs` 改用原文 + `provider-timeout.ts`（`timeoutSecsValue`）。此前 `type=number` 对 `1e` 只暴露空 `.value`、`validate()` 把空当「未填」，停在模型 tab 保存会用整目录回写把已配置的 `apis.<kind>.timeout_secs` 静默删掉。现在隐藏 tab / 折叠高级块下的畸形原文仍被拦下并在可读横幅报错（零 `PUT`），合法指数仍投影为数字（`1e3` → `1000`），既有的整目录回写与 `1e3` 口径不变。

追加的浏览器证据（同一隔离环境，`put_mode` / `route_mode` 新增 `delay_fail` 与 `delay_secs` 旋钮）：

| 场景 | 断言 |
|------|------|
| 编辑表单延迟保存（桌面，`put_mode=delay`）期间按 Escape / 派发遮罩 `pointerdown` | 编辑弹框仍在、`保存中...`、X 图标消失、页脚取消禁用、模型输入 / 添加 / 删除 / 路由 / combobox 均 `disabled`；`PUT` 恰好 1 个；成功后只关编辑弹框并打开路由确认（预填 `restricted/pend4`） |
| 编辑表单延迟失败（桌面，`put_mode=delay_fail`） | 弹框仍在、横幅显示后端原文、模型草稿保留、X / 取消 / 保存恢复；仅 1 个 `PUT`、无路由请求 |
| 编辑表单延迟保存成功（375px，`put_mode=delay`）期间按 Escape | 抽屉仍在、`保存中...`；成功后只剩路由抽屉（1 层）、预填 `restricted/mob-pend`、1 个 `PUT` |
| 编辑表单延迟失败（375px，`put_mode=delay_fail`） | 抽屉仍在、横幅 + `mob-fail` 草稿保留、保存恢复可用；仅 1 个 `PUT` |
| 编辑表单普通保存（非上下文，`put_mode=delay`）期间 Escape / 遮罩 | 同样不关闭，成功后正常关闭 |
| 路由确认延迟 POST（桌面 + 375px，`route_mode=delay`）期间 Escape / 遮罩 | 弹框 / 抽屉仍在、`创建中`、X 图标消失、取消禁用；成功后只关它自己（桌面编辑弹框保留；移动端剩 1 层编辑抽屉）、恰 1 个路由 POST |
| 路由确认延迟失败（桌面 + 375px，`route_mode=delay_fail`） | 弹框 / 抽屉仍在、名称保留、确认恢复可用、toast 后端原文；仅 1 个路由 POST、0 个 provider 写 |
| 非空剩余列表：提示「drop」后同一 tick 删除 + 确认 | 提示消失、无 `POST /api/providers` / `PUT` / 路由请求、无路由弹框 |
| 空剩余列表：唯一模型提示后同一 tick 删除 + 确认 | 同上（空 allowlist 未成为删除候选的通行证） |
| 慢速新建（`post_mode=delay`）期间尝试改模型 | combobox / 路由 / 删除均 `disabled`；`POST` body 的 `enabled_models` 与页面快照一致（`["a","b"]`）、继续路由目标为 `b` |
| 编辑 + 隐藏 tab / 折叠高级块下三个 section 超时均为 `1e` | 0 个 `PUT`，横幅 `chunk timeout 必须是正整数（秒）`；切回 APIs 后三个输入仍逐字为 `1e`（草稿未丢） |
| 同上逐个修正：`timeout=1e3` + `chunk=2` + `ttfb=1e` | 0 个 `PUT`，横幅 `TTFB timeout 必须是正整数（秒）` |
| `ttfb=1e3` 后保存 | 1 个 `PUT`：`apis.chat_completions = {base_url, timeout_secs:1000, chunk_timeout_secs:2, ttfb_timeout_secs:1000}`（整目录无损、指数投影为数字） |
| 编辑基础超时填 `1e` → 保存 | 0 个 `PUT`，横幅「超时时间必须是正整数（秒）」，输入原文保留（不再被当成未填） |
| 编辑基础超时填 `1e3` → 保存 | 1 个 `PUT`，`timeout_secs:1000`，三个 section 超时 1000 / 2 / 1000 原样保留 |

### 第三轮（评审 9）

`ModelManager` 虽然把 `disabled` 传给了 `Combobox`，但共享组件的 `disabled` 契约并不完整：只禁用了外层 trigger，徽标里的移除按钮仍可 Tab 聚焦并用 Enter 触发（`removeItem()` 不检查 `disabled`），保存开始前已打开的选项弹层也没有守卫（`handleSelect()` 不检查 `disabled`）。外层按钮的 `pointer-events-none` 只挡住鼠标，挡不住键盘。延迟保存期间从这两条路径改草稿，会绕过 `await` 前的快照：成功后表单关闭、改动被静默丢弃，失败时「已锁定」的表单其实已经变了。

修法分两层：

- **共享 `Combobox` 补齐 `disabled` 契约**（只改 `disabled` 路径，不动 shadcn 生成的 `ui/` 包装）：徽标移除按钮加 `:disabled`（不可聚焦 / 不可点击，`disabled:pointer-events-none disabled:opacity-50`），`removeItem()` 与 `handleSelect()` 在 `props.disabled` 时早退，`watch(() => props.disabled)` 在变为禁用时关闭已打开的弹层。
- **模型边界的同 tick 闸**：子组件的 `disabled` prop 要等下一次渲染才生效，所以两个表单不再 `v-model:enabled-models` 直通，而是 `@update:enabled-models="onEnabledModelsUpdate"`；`adding` / `saving` 为真时丢弃更新（父级状态是同步的，因此同一 tick 的激活也拦得住）。

追加的浏览器证据（延迟 4–8s）：

| 场景 | 断言 |
|------|------|
| 编辑表单延迟保存期间，键盘聚焦模型徽标的移除按钮并 Enter / click | 移除按钮 `disabled`、`focus()` 不生效、草稿不变（`saved-model,x,y,z,w`）；`PUT` body 保持同一列表；成功后继续打开 `restricted/w` 的路由确认 |
| 新建表单延迟保存期间同样操作 | 徽标移除按钮全部 `disabled`、`focus()` 不生效、草稿不变；`POST` body 为 `["p","q"]`；成功后继续 `addcb/q` |
| 延迟保存开始前已打开选项弹层；同一 tick 内「确认保存 + 点选一个已选选项」 | 弹层被关闭、选中集合不变、请求 body 不变 |
| 编辑表单延迟保存失败 | 横幅显示后端原文，模型草稿仍是未改动的 `saved-model,f1,f2`，`PUT` body 同一列表，徽标移除按钮恢复可用 |
| 空闲态（非保存中） | 键盘移除徽标（`f1`）正常生效、已打开弹层里点选（`f1`）正常加回 |
