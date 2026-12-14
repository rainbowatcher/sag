---
created: 2026-12-14
updated: 2026-12-14
type: 修复
---

# 0019 — 供应商表单保存期间锁定全部草稿入口与快捷路由名称锁

## 动机

两个供应商表单在写请求在途时只锁住了模型 tab：`ProviderAddForm`（`adding`）与 `ProviderEditForm`（`saving`）期间，基础 tab 的名称 / 超时、`ProviderBasicFields`（key 增删、`key_strategy`、`proxy_mode`）、`ApisEditor`（section 增删、`base_url`、`models_endpoint`、三个超时、fallback 单选、探针面板）、`ProviderAdvancedTab`（headers / `body_overrides` / `strip_fields` / `role_mappings`）全部仍可编辑。payload 在 `await` 之前就已快照，于是这些编辑**既不进本次请求、也不改变界面提示**：用户以为改了，落库的是旧值，且没有任何提示——静默丢弃。

异步入口更直接：`ApisEditor.onProbeBackfill` 是 `ProtocolProbePanel` 在 `await store.probeProtocols(...)` 之后才 emit 的，回填发生在父表单 `await` 期间时会直接改写 `apis` 草稿（探针**不**自动回填，必须点「回填 N 个协议」，因此这条只在「先探测、再保存、再回填」的时序上可达）。

`QuickRouteDialog` 的名称输入同样没有跟随 `creatingRoute`：`disabled` 只加在确认 / 取消按钮上，待定 `POST /api/routes` 期间输入框仍可编辑，同一 tick 的击键会改写已发出请求的名称，弹框显示的就不再是正在创建的路由。

## 需求变更

- `requirements.md`「模型快捷建路由的保存门禁与保存后继续（0018）」的「保存期间锁定会改变目标的控件」一条：锁定范围从「模型输入 / 添加 / 删除 / 快捷路由按钮 / combobox」扩展为**全部草稿入口**（基础、APIs、模型、高级四个面板子树，含嵌套的 key / KV 行编辑器与浮层触发器），并新增「异步回填在锁定期间丢弃」「失败解锁保留草稿」两条
- 同组新增「待定路由 POST 期间名称输入禁用，且同一 tick 的写入被丢弃」一条
- 变更记录追加 0019

## 代码变更

| 文件 | 变更 |
|------|------|
| [`sag-ui/src/components/providers/ProviderAddForm.vue`](sag-ui/src/components/providers/ProviderAddForm.vue) | 四个 `TabsContent` 面板体加 `:inert`、滚动容器加 `:aria-busy`、`ApisEditor` 传 `:locked`，三者的锁源是新增的 `inFlight`（**只**在 `POST` 被 await 期间为真）而不是 `adding`；tab 条保持在锁外；`revealAndFocus` 改为校验真实 `document.activeElement`，被拒时回退到错误横幅 |
| [`sag-ui/src/components/providers/ProviderEditForm.vue`](sag-ui/src/components/providers/ProviderEditForm.vue) | 同上，锁源为新增的 `inFlight`（`PUT` 在途），`saving` 继续管按钮 / 关闭 / 重入 |
| [`sag-ui/src/components/providers/ApisEditor.vue`](sag-ui/src/components/providers/ApisEditor.vue) | 新增 `locked` prop 与 `draftLocked()` 写入闸：`addSection` / `removeSection` / `updateSection` / `onFallbackChange` / `onProbeBackfill` 在锁定期一律丢弃（异步回填与同步改动同一道闸） |
| [`sag-ui/src/components/providers/QuickRouteDialog.vue`](sag-ui/src/components/providers/QuickRouteDialog.vue) | 名称输入换成**完全受控的原生 `<input>`**（`:value` + `@input`，class 镜像 `ui/input/Input.vue`，不改生成组件）+ `:disabled="creatingRoute"`；`onRouteNameInput` 走 `applyRouteNameInput`，被拒时把原生值也改回去（草稿 = DOM = payload） |
| [`sag-ui/src/lib/quickRoute.ts`](sag-ui/src/lib/quickRoute.ts) | 新增纯函数 `applyRouteNameInput(current, incoming, creating)`：`creating` 为真时返回 `current` |
| [`sag-ui/src/lib/quickRoute.test.ts`](sag-ui/src/lib/quickRoute.test.ts) | 补 `applyRouteNameInput` 的四条断言（空闲写入 / 锁定期丢弃 / 空闲清空 / 空草稿锁定） |

## 测试

- 单元（`pnpm -C sag-ui test` → `src/lib/quickRoute.test.ts`）：`applyRouteNameInput` 的「待定 POST 期间丢弃写入」与空闲直通，含空草稿边界
- 隔离浏览器回归（本地 Vite + 独立 `ThreadingHTTPServer` 假网关，`post_mode` / `put_mode` / `route_mode` 文件旋钮与 `delay_secs`，`/seed` 预置 provider；会话只把 `localStorage.sag-connection` 指向假网关，不触碰真实配置 / 凭据）：
  1. 新建表单延迟成功（`post_mode=delay`）：`POST` 在途时四个 `role=tabpanel` 均 `inert`、`aria-busy="true"`，tab 条仍可切（点「模型」后该面板 `data-state=active`）；点名称输入后 `document.activeElement` 落在面板外、真实按键不改变输入值；成功后弹框关闭、`POST /api/providers` 恰 1 次，body 与本轮草稿逐字段一致（名称 / 超时 / key / base_url / header / strip_fields）
  2. 新建表单延迟失败（`post_mode=delay_fail`）：在途同上；失败落地后 `inert` 全部恢复 `false`、`aria-busy="false"`、横幅为后端原文、名称 / 超时 / key / header / strip_fields 全在，恰 1 次 `POST`；随后点「回填 1 个协议」立刻改写 `base_url`（证明在途时丢弃它的是写入闸）
  3. 新建表单在途写入闸（同一轮）：`移除 API section` 与 `回填 1 个协议` 用 `element.click()` 直接触发时 section 数不变、`base_url` 不变——闸在事件处理层，不依赖 `inert` 是否生效
  4. 编辑表单延迟失败（`put_mode=delay_fail`）：在途四面板 `inert` + `aria-busy="true"`、真实按键不改 `base_url`、`移除 API section` 被丢弃；失败后解锁，`#edit-timeout-secs` 与新 `base_url` 保留，恰 1 次 `PUT`
  5. 编辑表单「保存并继续」在途（`put_mode=delay_fail`，受限 provider + 草稿模型）：点「保存并继续」后提示条消失、四面板 `inert`、模型 tab 内的 combobox 不展开（`aria-expanded="false"`、零 `listbox`）、徽标移除按钮被丢弃（`draft-lock` 仍在）；失败后解锁、草稿模型仍在、无路由弹框、错误横幅可见
  6. 快捷路由确认（宿主一：编辑表单内的 `ModelManager`，`route_mode=delay_fail`）：确认后 `#quick-route-name` `disabled=true`、聚焦落到 `body`、真实按键不改值；失败后弹框仍在、名称仍为预填的 `restricted/saved-model`、输入恢复可编辑
  7. 快捷路由确认（宿主二：`ProviderList` 平级弹框，`post_mode=delay` + `route_mode=delay_fail`）：保存后继续 → 供应商表单关闭、路由确认单层打开并预填 `quickprov/qm`；确认后名称 `disabled`、聚焦落空、真实按键不改值；路由失败后弹框与名称保留、输入恢复可编辑
  8. 375px 抽屉（`post_mode=delay_fail`）：`data-vaul-drawer` 1 层，在途四面板 `inert` + `aria-busy`、聚焦落空、真实按键不改名称；失败后解锁且草稿保留

## 未纳入

- 同步控件（`ProviderBasicFields` / `ProviderAdvancedTab` / 基础 tab 输入）没有各自的 `locked` prop：它们由容器 `inert` 覆盖，只有 `ApisEditor`（唯一拥有异步写入口、且其草稿参与校验）额外加了写入闸。事件由代码直接合成（`element.click()`）时这些控件仍会写草稿——不是用户可达路径，也不在本次需求内
- 未改动模型 tab 的既有 `disabled` 契约（0018 的 `Combobox` 完整契约）、未改 `ProviderModelsTab`、未新增依赖或组件测试基建

## 评审返工（第 1 轮）

两项 Major 同源于「锁的粒度」与「控件的状态归属」：

1. **校验期间被锁住导致无法聚焦错误字段**（Major 1）。原先 `adding` / `saving` 从提交一开始就为真，而 `inert` 直接绑在它上面，于是 `revealAndFocus` 在 `inert` 子树里调 `focus()` 被浏览器拒绝，焦点助手又只按「元素存在」返回成功，错误横幅的 fallback 永远不会触发——普通新建与「保存并继续」的无效超时 / key / `apis` / 高级 JSON 都受影响。修法：**把「请求在途」与「提交尝试」拆成两个状态**（`inFlight` vs `adding` / `saving`），`inert` / `aria-busy` / `ApisEditor.locked` 只跟 `inFlight`，按钮禁用、关闭守卫、双击重入仍跟 `adding` / `saving`；同时把 `revealAndFocus` 从「信助手的布尔」改为**校验真实 `document.activeElement`**（必须落在目标面板内且不是面板本身），被拒时回退到常显的错误横幅。
2. **同 tick 丢弃的输入仍留在原生值里**（Major 2）。`ui/input/Input.vue` 用 `useVModel(..., { passive: true })` 自持本地值，父级拒绝写入时子组件的本地值已变，而父值没变就不会触发重渲染——原生值、子组件状态与父草稿从此分叉：待定 `POST /api/routes` 用旧名、界面显示新名，失败重试仍发旧名，后续编辑还可能把被丢弃的文本重新写回草稿。修法：名称输入改为**完全受控的原生 `<input>`**（`:value` + `@input`，class 逐字镜像 `ui/input/Input.vue`，不改生成组件），`onRouteNameInput` 在拒绝时同时把 `input.value` 改回草稿值——草稿、DOM、payload 三者始终同一个字符串。

返工后的浏览器证据（同一隔离环境）：

9. **校验失败的焦点**（`post_mode` / `put_mode=ok`，零写请求）：基础超时 `1e` → 提交后 `document.activeElement.id === "timeout_secs"`、基础 tab `data-state=active`、横幅「超时时间必须是正整数（秒）」、`POST` 0；清空 key → `activeElement` 为第一个 key 输入（`placeholder` 以 `sk-` 开头）、横幅「至少需要一个 API key」；`base_url` 留空 → `activeElement.id === "base-url-1"`、APIs tab active；`body_overrides` 填非法 JSON（key `max_tokens`）→ `activeElement.value === "max_tokens"`、高级 tab active；名称为空 → `activeElement.id === "name"`、`aria-invalid="true"`、横幅「名称不能为空」、`POST` 0（这些断言读的是真实 `document.activeElement`，不是助手的返回值）
10. **锁仍然只在请求在途生效**（`post_mode=delay` / `delay_fail`）：在途时四面板 `inert`、`aria-busy="true"`；失败落地后 `inert` 全 `false`、`aria-busy="false"`、名称与 `base_url` 保留、横幅为后端原文、`POST` 恰 1 次；在途时 `element.click()` 直点「回填 1 个协议」被丢弃（`base_url` 不变），解锁后同一点击立刻改写为 `https://probed.test/v1`
11. **编辑表单与「保存并继续」**（`put_mode=delay_fail`）：普通保存在途四面板 `inert` + `aria-busy="true"`，失败后解锁、`#edit-timeout-secs`=`77` 保留、横幅「mock provider update failed」；「保存并继续」在途提示条消失且四面板 `inert`，失败后解锁、草稿模型仍在、无路由弹框
12. **375px 抽屉**（`post_mode=delay_fail`）：`data-vaul-drawer` 1 层，在途四面板 `inert` + `aria-busy="true"`，失败后解锁、名称与 `base_url` 草稿保留
13. **同 tick 名称输入（两个宿主）**（`route_mode=delay_fail`）：在同一个 JS 任务里点「确认」后立刻 `input.value='renamed-by-ime'` + `dispatchEvent(new Event('input'))` → `input.value` 被改回草稿名（`restricted/saved-model` / `qprov2/qm2`），下一次渲染后 `disabled=true`，真实按键不改值；`POST /api/routes` 的 `model_name` 即草稿名；失败后弹框保留、值为草稿名、输入恢复可编辑，继续键入得到 `restricted/sYaved-model`（被丢弃的 `renamed-by-ime` 不会复活），重试的 payload 就是这个可见名
