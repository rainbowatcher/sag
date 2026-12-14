---
created: 2026-06-26
updated: 2026-12-14
---

# UI 管理面板 — 规格

## 关键文件

### 入口与路由

- [sag-ui/src/main.ts](../../../sag-ui/src/main.ts) — Vue 应用入口：createPinia + createRouter + mount
- [sag-ui/src/App.vue](../../../sag-ui/src/App.vue) — 根组件：TooltipProvider、连接验证 loading overlay、Toaster、RouterView
- [sag-ui/src/router/index.ts](../../../sag-ui/src/router/index.ts) — 路由定义（懒加载 6 个路由）+ `beforeEach` 导航守卫

### 构建

- [sag-ui/vite.config.ts](../../../sag-ui/vite.config.ts) — Vite 构建配置：`codeSplitting.groups` 将 `chart.js` / `vue-chartjs` 拆为 `vendor-chart`（懒加载 chunk）
- [sag-ui/index.html](../../../sag-ui/index.html) — SPA 入口模板（主题预置脚本 + `#app` 挂载点；不引用任何不存在的静态资源）
- [sag-ui/scripts/alias-loader.mjs](../../../sag-ui/scripts/alias-loader.mjs) — 测试用 ESM loader（`module.register` + `data:` URL 的 resolve hook）：把 `@/` 映射到 `src/`，并为 `src/` 内的无扩展名说明符补 `.ts` / `.tsx` / `/index.ts`（`node_modules` 解析不受影响），使经别名取值的 store 模块能被 node test runner 直接导入；由 `test` 脚本的 `--import` 注册，不改动任何既有测试文件

### 状态管理

- [sag-ui/src/stores/connection.ts](../../../sag-ui/src/stores/connection.ts) — 连接生命周期：localStorage 持久化、Bearer token 同步、健康检查验证、TTL 30 天过期、401 全局拦截
- [sag-ui/src/stores/health.ts](../../../sag-ui/src/stores/health.ts) — 网关版本号和在线状态轮询
- [sag-ui/src/stores/gatewayConfig.ts](../../../sag-ui/src/stores/gatewayConfig.ts) — `GET|PUT /api/config` 的快照 / 保存（401 → `handle401()`）；隐私设置沿用同一份 `config` / `saving` / `error` 与泛型透传，不另建 store
- [sag-ui/src/stores/providers.ts](../../../sag-ui/src/stores/providers.ts) — Provider CRUD + 上游模型拉取 + 乐观删除+回滚
- [sag-ui/src/stores/routes.ts](../../../sag-ui/src/stores/routes.ts) — Route CRUD + provider models 懒加载
- [sag-ui/src/stores/analytics.ts](../../../sag-ui/src/stores/analytics.ts) — Stats、Logs、Cache、Trend、Distribution 查询 + 分页状态管理
- [sag-ui/src/stores/sessionAffinity.ts](../../../sag-ui/src/stores/sessionAffinity.ts) — 会话亲和 pin 的查询（`GET /api/session-affinity`）与清除（按 `key` / 按 `model`）；查询全作用域记账：`loading: Record<string, boolean>` 与 `errors: Record<string, string>`（键 = `params.model ?? ""`，`""` 为全量拉取），`generation` token 也按 scope 记（`Map<scope, number>`，陈旧响应只跳过自己 scope 的写入）；成功路径经 `mergeSessionEntries` 按 model 换桶（`{ model }` 只替换该 model 的桶，全量拉取整体替换）并只清本 scope 的 error，失败路径保留上一次成功数据、只写 `errors[scope]`；**启动 / 重试不清 error**（重试期间保留旧错误，避免 loading / 空态闪现），内部 `clearError(scope)` 先用 `Object.hasOwn(errors, scope)` 守卫、再解构剔除，只删匹配键（防原型链键）；删除自身不 refetch
- [sag-ui/src/stores/inflight.ts](../../../sag-ui/src/stores/inflight.ts) — 实时在途计数 store（`GET /api/inflight` SSE）：`snapshot` / `connected` / `stale` + 派生 `activeRoutes` / `total` / `hasTraffic`；`start()` 组装头（axios 默认头 + `x-api-key`）并只消费 `event === "inflight"` 帧，401/403 → `handle401()` 且停止重连；`stop()` 关闭流但保留快照；SSE client 存在闭包中（不进 reactive state）

### 页面

- [sag-ui/src/pages/DashboardPage.vue](../../../sag-ui/src/pages/DashboardPage.vue) — 仪表板：统计卡片 + Token/Calls 趋势折线图 + 调用分布饼图
- [sag-ui/src/pages/ProvidersPage.vue](../../../sag-ui/src/pages/ProvidersPage.vue) — Provider 列表页（组合 ProviderList + ProviderAddForm）
- [sag-ui/src/pages/RoutesPage.vue](../../../sag-ui/src/pages/RoutesPage.vue) — Route 列表页（组合 RouteActivityBar + RouteList + RouteAddForm；挂载时 `inflightStore.start()`、卸载时 `stop()`）
- [sag-ui/src/pages/AnalyticsPage.vue](../../../sag-ui/src/pages/AnalyticsPage.vue) — 用量统计（Stats + Cache 双 Tab）
- [sag-ui/src/pages/LogsPage.vue](../../../sag-ui/src/pages/LogsPage.vue) — 请求日志（表格 + 筛选 + 分页；Client 列之后为 Session 列，点击单元格即套用会话筛选；应用会话过滤时在筛选栏与表格之间渲染 `SessionInfoCard`）
- [sag-ui/src/pages/ConnectPage.vue](../../../sag-ui/src/pages/ConnectPage.vue) — 连接配置页面
- [sag-ui/src/pages/SettingsPage.vue](../../../sag-ui/src/pages/SettingsPage.vue) — 设置页外壳：按 `SETTINGS_TABS` 渲染 tab trigger / content，隐私 tab 位于「API 鉴权」之后、「重试退避」之前；挂载时并行取 `settings`（鉴权）与 `gatewayConfig`（运行时 / 隐私）快照，不复制布局壳

### 核心组件

- [sag-ui/src/components/AppLayout.vue](../../../sag-ui/src/components/AppLayout.vue) — 侧边栏 + 主内容区布局，响应式断点控制内容宽度和侧边栏宽度
- [sag-ui/src/components/providers/ProviderList.vue](../../../sag-ui/src/components/providers/ProviderList.vue) — Provider 列表（TanStack Table）
- [sag-ui/src/components/providers/ProviderAddForm.vue](../../../sag-ui/src/components/providers/ProviderAddForm.vue) — Provider 添加表单；四个 tab 常驻，校验与显隐解耦，错误按 tab 定位（见「新建供应商表单：校验、错误定位与保存锁定」）；`POST` 在途（`inFlight`）时四个面板体整体 `inert`（tab 条除外），`revealAndFocus` 校验真实 `document.activeElement`
- [sag-ui/src/components/ApiKeyEditor.vue](../../../sag-ui/src/components/ApiKeyEditor.vue) — provider API key 行编辑器（新建 / 编辑共用）：删除按钮显式 `type="button"`，并 `defineExpose({ focusFirstKey })` 供表单定位第一个 key 输入
- [sag-ui/src/components/KvEditor.vue](../../../sag-ui/src/components/KvEditor.vue) — 通用 KV 行编辑器（headers / body_overrides / role_mappings / model_overrides 共用）：行删除按钮显式 `type="button"`，避免在表单内触发隐式提交
- [sag-ui/src/components/ModelManager.vue](../../../sag-ui/src/components/ModelManager.vue) — 模型启停列表 + 上游模型刷新 + 「创建路由」快捷入口：模型测试 / 创建路由 / 删除模型三颗行内按钮同样显式 `type="button"`；路由入口按 `routeNeedsProviderSave(persistedProvider, model)` 分流——可直接建时就地渲染 `QuickRouteDialog`，需要保存时改出就地确认条（`role="alertdialog"`，取消 / 「保存并继续」，打开时聚焦确认按钮、Escape 取消），确认后先移除提示再 emit `saveAndContinue`
- [sag-ui/src/components/providers/QuickRouteDialog.vue](../../../sag-ui/src/components/providers/QuickRouteDialog.vue) — 模型快捷建路由的确认弹框（props `open` / `providerName` / `model`，`update:open` 受控；Dialog/Drawer 双轨由 `useResponsiveModal` 驱动）：打开时用 `defaultRouteName` 预填、`routes` 为空时拉取、重名提示、失败只 toast 并保留名称，`confirmCreateRoute()` 带 `creatingRoute` 重入闸；待定 POST 期间名称输入（**完全受控的原生 `<input>`**，`:value` + `@input`，class 镜像 `ui/input/Input.vue`）`disabled` 且 `@input` 走 `applyRouteNameInput`、被拒时同步回退原生值，并禁止 Escape / 遮罩 / 关闭图标 / 抽屉拖拽，以免旧结果关掉新弹框
- [sag-ui/src/lib/quickRoute.ts](../../../sag-ui/src/lib/quickRoute.ts) — 快捷建路由资格的唯一判据 `routeNeedsProviderSave(persisted, model)`（持久化 provider 才是 oracle；`enabled_models` 为空 = 不限制）+ `defaultRouteName` + 名称草稿写入闸 `applyRouteNameInput(current, incoming, creating)`（待定 POST 期间返回原值）
- [sag-ui/src/components/providers/ProviderModelsTab.vue](../../../sag-ui/src/components/providers/ProviderModelsTab.vue) — 模型 tab 容器：透传 `persistedProvider` 与 `saveAndContinue`
- [sag-ui/src/lib/provider-timeout.ts](../../../sag-ui/src/lib/provider-timeout.ts) — `*_timeout_secs` 的唯一判据：`parseTimeoutSecs` / `isValidTimeoutSecs` / `timeoutSecsValue`（可选；填写则必须是能放进 `u64` 的正整数，上界 `Number.MAX_SAFE_INTEGER`）
- [sag-ui/src/components/providers/ProviderEditForm.vue](../../../sag-ui/src/components/providers/ProviderEditForm.vue) — Provider 编辑表单（Dialog/Drawer 双轨，由 useResponsiveModal 驱动）：四个 tab 常驻（与 Add 同构），`saving` 期间像 Add 的 `adding` 一样封锁 Escape / 遮罩 / 关闭图标 / 抽屉拖拽，`PUT` 在途（`inFlight`）时四个面板体整体 `inert`，基础 `timeout_secs` 与 section 超时均为原文 + `provider-timeout.ts` 判据
- [sag-ui/src/components/providers/ApisEditor.vue](../../../sag-ui/src/components/providers/ApisEditor.vue) — Provider 架构（`providers[].apis`）目录编辑器：渲染顺序由 `API_KIND_ORDER` 决定（chat IR 三协议在前，`systemone` 排在 `image` 之前），逐类 API 一行；回写经 `src/lib/apis-catalog.ts` 的 `draftsToCatalog(drafts, base, order)` 做保真合并——`order` 内的 key 由草稿决定（草稿没有则删除），基底只透传**不在** order 里的 key，因此配置里存在的未知 `apis` 节点不会被保存动作静默丢弃；fallback 校正在组件内联完成（守卫 `PROTOCOL_KINDS.has(kind)`，协议数 ≤1 时清空 fallback）；`systemone` 行内提示不支持协议探针 / 模型测试；`locked` prop 在保存期间锁住全部草稿写入（含探针回填）
- [sag-ui/src/components/routes/RouteActivityBar.vue](../../../sag-ui/src/components/routes/RouteActivityBar.vue) — 表格上方的实时活动徽章行：`◉ 处理中 N` + 标题内联 Info Tooltip、逐 route 徽章（脉冲绿点 + 等宽 `model_name` 截断 + `×count`）、`stale` 置灰 + 「连接断开，重连中…」、全零时「空闲」占位、无快照时整行不渲染
- [sag-ui/src/components/routes/RouteList.vue](../../../sag-ui/src/components/routes/RouteList.vue) — Route 列表（TanStack Table + 排序）；active target 单元格在 session_sticky 行无 active target 时不再渲染 `-` 占位，只返回该行的 pin 浮层（非 session_sticky 行无 active target 时仍渲染 `-`，其 pin 浮层为 `null`）
- [sag-ui/src/components/routes/RouteEditForm.vue](../../../sag-ui/src/components/routes/RouteEditForm.vue) — Route 编辑表单
- [sag-ui/src/components/routes/TargetEditor.vue](../../../sag-ui/src/components/routes/TargetEditor.vue) — Target 编辑器（provider + real_model + priority + retries；新增走浮窗批量选择）
- [sag-ui/src/components/routes/TargetPickerDialog.vue](../../../sag-ui/src/components/routes/TargetPickerDialog.vue) — Target 浮窗选择器（搜索 + 分组多选 + 差异化确认；Dialog/Drawer 双轨，由 useResponsiveModal 驱动）
- [sag-ui/src/components/routes/SessionAffinityPopover.vue](../../../sag-ui/src/components/routes/SessionAffinityPopover.vue) — 会话 pin 浮层（props `model`，emit `changed`）：展示某请求模型空间的 pin（provider/real_model、key 前 8 位、source、age、剩余 TTL）+ 逐条清除 + 按模型两步确认清空；钥匙 icon 另包一层**受控** `Tooltip :open="(hovering || focused) && !open"`（不传 `disabled`：reka 的 `disabled` 会清空 trigger 监听对象、让 `hasPointerMoveOpened` 卡住，浮层关闭后指针原地不动再 hover 永不重现预览；组件自管 `hovering`（`pointerenter` 过滤 `pointerType === "touch"`、`pointerleave` 复位）与 `focused`（`@focus` 仅 `:focus-visible` 时置真、`@blur` 复位））做只读 hover/聚焦预览（`side="left"`，无清除入口），两份列表共用 `sortedRows`（活跃顶置；过期行 Tooltip `opacity-70`、浮层 `text-muted-foreground opacity-60`），hover/聚焦拉取需同时满足「距上次拉取完成满 `HOVER_REFRESH_MS`（3000ms）」与「本行 scope 无在途请求」（`ensureFresh()` 用 `loadingForModel(store.loading, props.model)` 短路，慢请求未结算时再次 hover / focus 不会排入第二个相同请求）；错误 / loading 均按本行 scope 取值（`errorForModel(store.errors, props.model)`、`loadingForModel(store.loading, props.model)`）且 **rows 优先渲染**：`rows.length > 0` 时始终出列表，同 scope 错误降级为列表下方非阻塞小字提示，`rows` 为空才走 loading → 同 scope error → 空态
- [sag-ui/src/components/SessionInfoCard.vue](../../../sag-ui/src/components/SessionInfoCard.vue) — 会话信息卡（props `session` / `sessionKey`）：会话键 + 来源徽标 + 会话 ID + 首条消息，首末时间在来源 tooltip；`session === null` 时降级为「只有会话键 + 降级文案」
- [sag-ui/src/lib/sessionInfo.ts](../../../sag-ui/src/lib/sessionInfo.ts) — 会话卡的展示纯函数：来源收窄、空值占位（`—`）、preview 折叠与截断、时间格式化
- [sag-ui/src/lib/sse.ts](../../../sag-ui/src/lib/sse.ts) — 通用 SSE 客户端（`fetch` + `ReadableStream`）：`createSseParser`（跨 chunk 分帧、`: ping` 注释、多行 `data`、flush 尾帧）、`nextRetryDelay`（指数退避 + 封顶）、`headersFromDefaults`、`SseHttpError` / `isAuthFailure`（401/403）、`createSseClient`（单飞循环 + `stop()` abort + `running` 闸保证 stop 后零投递）
- [sag-ui/src/lib/inflight.ts](../../../sag-ui/src/lib/inflight.ts) — 在途计数的纯函数：`emptyInflightState`、`parseInflightSnapshot`（容错解析 + 本地降序）、`applySnapshot`（整体替换 + 清 `stale`）、`markConnected` / `markDisconnected`（保留快照标 `stale`）、`activeRouteCounts`（仅 `count > 0`）、`resolveSseUrl`
- [sag-ui/src/components/Combobox.vue](../../../sag-ui/src/components/Combobox.vue) — 通用模糊搜索下拉框
- [sag-ui/src/components/settings/PrivacyForm.vue](../../../sag-ui/src/components/settings/PrivacyForm.vue) — 隐私设置表单：已确认配置 / 草稿双摘要、三模式、8 个内置检测器、词表与正则行编辑、盐值替换、只读保护范围、底部显式保存与撤销；读取中 / 读取失败 / 快照缺 `privacy` 三态都不渲染可编辑表单

### 工具函数与类型

- [sag-ui/src/lib/client.ts](../../../sag-ui/src/lib/client.ts) — 共享 axios 实例（Authorization header 由 connection store 同步）
- [sag-ui/src/lib/utils.ts](../../../sag-ui/src/lib/utils.ts) — `cn()`、`getErrorMessage()`、`formatDuration()`、`successRateColor()`
- [sag-ui/src/lib/targetPicker.ts](../../../sag-ui/src/lib/targetPicker.ts) — Target 浮窗的纯选择逻辑：`provider+model` 集合键、分组构建（含禁用/orphan）、搜索过滤、勾选集合 ↔ target 行的 diff 与合并（type-only import，可被 node test runner 直接加载）
- [sag-ui/src/lib/apis-catalog.ts](../../../sag-ui/src/lib/apis-catalog.ts) — API 目录的纯函数：`catalogToDrafts(apis, order)`（基底 → 按 order 排布的有序草稿，只为 `apis` 中**已存在**的 kind 生成草稿，缺节点不补）、`draftsToCatalog(drafts, base, order)`（保真回写——`order` 内 key 由草稿决定（草稿没有则删除，`base` 无法复活），基底中不在 order 里的键原样透传，保真、不改入参）。保真是 **key 级**的：`apis` 目录中 UI 未管理的 key 原样透传；section **内部字段**以编辑器渲染的为准，`ApiConfig.model_strip_fields` 目前不在编辑器字段集中（既有行为，非本轮引入，后续单独修）
- [sag-ui/src/lib/routePipeline.ts](../../../sag-ui/src/lib/routePipeline.ts) — route `pipeline` 相关的纯判定 / 载荷构造层，`RouteAddForm` 与 `RouteEditForm` 共用：`PIPELINES`（`as const satisfies readonly Pipeline[]`，三值单一来源）、`isPipeline`（DOM / API 值收窄）、`showsApiEndpoint`（仅 `image` 为真）、`supportsSessionSticky`（仅 `systemone` 为假）、`pipelineSwitchReset(to, strategy)`（切换 pipeline 时需改写的字段：非 image 清 endpoint，非 session-sticky 支持者清两个会话字段且 `session_sticky` 回退 `sticky_failover`；**缺键 = 不动**）、`createEndpointField`（非 image 返回 `{}`，即省略 key）、`updateEndpointField`（非 image 返回 `null`，triple-state patch 的「清除」形态）
- [sag-ui/src/lib/sessionAffinity.ts](../../../sag-ui/src/lib/sessionAffinity.ts) — 会话 pin 的纯函数：`shortSessionKey(key, length = 8)`（展示前缀，删除仍用全量 key）、`isPinActive(entry)`（`expires_in_secs === null || > 0` 为活跃）、`sortPins(entries)`（活跃组在前、组内 stable，返回新数组不改入参）、`mergeSessionEntries(prev, incoming, model?)`（共享 store 的换桶语义：`model` 未指定时整体替换、给定则只替换该 model 的桶并保留其他行数据，返回新数组不改入参）、`errorForModel(errors, model)`（按 fetch 作用域取值：`Object.hasOwn(errors, model)` 为真时返回 `errors[model]`、否则 `null`——`""` 是全量拉取的作用域键，只被全量视图读取；必须用 `Object.hasOwn` 而非裸取值，裸 `errors[model]` 会走原型链，模型名恰好是 `constructor` / `toString` 时会把 `Function` 当错误文案渲染）、`loadingForModel(loading, model)`（按 fetch 作用域取在途标志：`Object.hasOwn(loading, model)` 为真时返回 `loading[model]`、否则 `false`，与 `errorForModel` 对称；裸 `loading[model] ?? false` 同样会走原型链，`constructor` / `toString` 会拿到非 `nullish` 的 `Function`，`?? false` 不生效、该行 loading 恒真）；同 targetPicker 一样可被 node test runner 直接加载
- [sag-ui/src/lib/settingsTabs.ts](../../../sag-ui/src/lib/settingsTabs.ts) — 设置 tab 的顺序单一来源（`value` 即 `?tab=`，`DEFAULT_SETTINGS_TAB = "network"`）；`SidebarNav` 复用同一 `SETTINGS_TABS`，隐私入口因此没有单独的导航代码
- [sag-ui/src/lib/privacyConfig.ts](../../../sag-ui/src/lib/privacyConfig.ts) — 隐私表单纯逻辑：`createPrivacyDraft`（快照 → 草稿，深拷贝、`newSalt` 恒空）、`getPrivacyChanges`（逐字段 dirty）、`validatePrivacyDraft`（只判必填，按行 id）、`buildPrivacyPayload`（整节 payload，去 UI 行 id 与 `salt_configured`）
- [sag-ui/src/types/api.ts](../../../sag-ui/src/types/api.ts) — 所有 API 类型定义（Provider、RouteConfig、CallLog、StatsRow 等）；隐私侧为 `PrivacyMode` / `PrivacyBuiltins` / `PrivacyCustomRegex` / `PrivacyWordList` / `PrivacyConfigFields` / `PrivacyConfigSnapshot` / `UpdatePrivacyConfigPayload`
- [sag-ui/src/composables/useTheme.ts](../../../sag-ui/src/composables/useTheme.ts) — 亮/暗主题切换（基于 `@vueuse/core` 的 `useDark`）
- [sag-ui/src/composables/useChartTheme.ts](../../../sag-ui/src/composables/useChartTheme.ts) — Chart.js 配色跟随主题（通过 DOM probe element 解析 CSS 变量）
- [sag-ui/src/composables/useResponsiveModal.ts](../../../sag-ui/src/composables/useResponsiveModal.ts) — Dialog/Drawer 双轨弹框：`MODAL_DESKTOP_QUERY`（768px）+ `Modal` 八槽位组件映射（Root/Content/Header/Title/Description/Footer/Close/Trigger）

### 多语言（i18n）

- [sag-ui/src/lib/i18n/index.ts](../../../sag-ui/src/lib/i18n/index.ts) — DIY i18n 核心：`t()` / `setLocale()` / `useI18n()` / `installI18n()`、locale 持久化与白名单校验、`<html lang>` 同步
- [sag-ui/src/lib/i18n/en.ts](../../../sag-ui/src/lib/i18n/en.ts) — canonical 英文字典（`as const`，704 key，含 `settings.privacy.*` 95 条），key 为稳定英文标识符
- [sag-ui/src/lib/i18n/zh.ts](../../../sag-ui/src/lib/i18n/zh.ts) — 中文译文（`Record<keyof typeof en, string>`，编译期与 en 齐平）
- [sag-ui/src/types/i18n.d.ts](../../../sag-ui/src/types/i18n.d.ts) — 声明 `ComponentCustomProperties.$t`，为模板中的 `$t()` 提供类型
- [sag-ui/scripts/check-i18n.mjs](../../../sag-ui/scripts/check-i18n.mjs) — 防回潮门禁：键/占位符齐平、花括号合法性、CJK 字面量扫描、dead-key 报告
- [sag-ui/src/lib/i18n/i18n.test.ts](../../../sag-ui/src/lib/i18n/i18n.test.ts) / [sag-ui/src/lib/i18n/i18n-form.test.ts](../../../sag-ui/src/lib/i18n/i18n-form.test.ts) — 边界测试与表单校验消息的 locale 切换回归

## 核心设计

### SPA 生命周期数据流

```mermaid
flowchart TD
    A[浏览器加载 index.html] --> B[main.ts: createApp + Pinia + Router]
    B --> C[App.vue mount]
    C --> D{navigation guard beforeEach}

    D -->|path === /connect| E[ConnectPage 渲染]
    D -->|已连接 & 已验证| F[AppLayout + RouterView]
    D -->|未连接| G[loadConnection from localStorage]
    G -->|无保存连接| E
    G -->|有保存连接| H[validateConnection → /health]
    H -->|健康检查通过| F
    H -->|失败 / 超时| E

    F --> I[AppLayout 侧边栏]
    I --> J{路由匹配}
    J -->|/| K[DashboardPage]
    J -->|/providers| L[ProvidersPage]
    J -->|/routes| M[RoutesPage]
    J -->|/analytics| N[AnalyticsPage]
    J -->|/logs| O[LogsPage]

    K --> P[onMounted: 并行 fetch]
    P --> Q[providers.fetchProviders]
    P --> R[routes.fetchRoutes]
    P --> S[analytics.fetchStats]
    P --> T[health.checkHealth]

    L --> U[ProviderList: TanStack Table]
    L --> V[ProviderAddForm / ProviderEditForm]

    M --> W[RouteList: TanStack Table + 排序]
    M --> X[RouteAddForm / RouteEditForm]

    N --> Y[Tabs: Stats / Cache]
    Y --> Z[fetchStats / fetchCacheStats]

    O --> AA[fetchLogs + 分页]
    AA --> AB[hasMoreLogs via sentinel row]
```

### 隐私设置的草稿与保存

```mermaid
flowchart TD
    A[打开 privacy tab] --> B[gatewayConfig.fetchConfig → GET /api/config]
    B -->|成功且含 privacy| C[createPrivacyDraft(snapshot) → 表单局部草稿]
    B -->|失败 / 快照无 privacy| D[错误或不可用 + 重试，不渲染可编辑表单]
    C --> E[编辑只改草稿，getPrivacyChanges 判定未保存]
    E -->|撤销| C
    E -->|保存| F[validatePrivacyDraft 只判必填]
    F -->|有错| E
    F -->|通过| G[buildPrivacyPayload → PUT /api/config]
    G -->|成功| H[用响应快照替换已确认配置并重建草稿]
    G -->|失败| I[保留草稿与 newSalt，提示保存未确认]
```

### 固定高度布局渲染数据流

```mermaid
flowchart TD
    subgraph AppLayout[AppLayout.vue — 根布局容器]
        direction LR
        ASIDE[aside: 侧边栏<br/>flex-col / w-60 xl:w-64 2xl:w-72<br/>nav: flex-1 占满高度]
        MAIN[main: flex-1 overflow-hidden<br/>主内容区不整体滚动]
    end

    MAIN --> PAGE{路由匹配 → 页面组件}

    subgraph Dashboard[DashboardPage]
        D_FIXED[shrink-0: 标题 + 4 张统计卡片<br/>+ 时间范围切换 + provider 筛选]
        D_SCROLL[flex-1 overflow-y-auto<br/>图表网格: 饼图 / Token趋势 / Calls趋势]
    end

    subgraph Providers[ProvidersPage → ProviderList]
        P_FIXED[shrink-0: 标题 + Add/Refresh 按钮<br/>+ 筛选栏 Model/Type/Sort]
        P_SCROLL[flex-1 → [&>div]:h-full → Table wrapper overflow-auto<br/>Provider 表格 TanStack Table: sticky 表头]
    end

    subgraph Routes[RoutesPage → RouteList]
        R_FIXED[shrink-0: 标题 + Add Route 按钮]
        R_SCROLL[flex-1 → [&>div]:h-full → Table wrapper overflow-auto<br/>Route 表格 TanStack Table: sticky 表头]
    end

    subgraph Analytics[AnalyticsPage]
        A_FIXED[shrink-0: 标题 + Tabs 标签栏<br/>+ 4 张统计卡片 + 筛选栏]
        A_SCROLL[flex-1 → [&>div]:h-full → Table wrapper overflow-auto<br/>Stats 表格 / Cache 表格: sticky 表头 + backdrop-blur]
    end

    subgraph Logs[LogsPage]
        L_FIXED1[shrink-0: 标题 + 筛选栏]
        L_SCROLL[flex-1 → [&>div]:h-full → Table wrapper overflow-auto<br/>日志表格 15 列（Client 后为 Session）: sticky 表头 + backdrop-blur]
        L_FIXED2[shrink-0: 分页控件]
    end

    PAGE -->|\/| Dashboard
    PAGE -->|\/providers| Providers
    PAGE -->|\/routes| Routes
    PAGE -->|\/analytics| Analytics
    PAGE -->|\/logs| Logs
```

## 关键决策

### DIY i18n 层 vs vue-i18n

`t()` / `useI18n()` / `installI18n()` 自行实现（`sag-ui/src/lib/i18n/`），不引入 `vue-i18n`。

**Trade-off**:
- ✅ 只需 2 个语言、无 ICU MessageFormat / 复数 / 日期格式化需求——`vue-i18n` 的 SFC block、legacy API、locale fallback 配置、`@intlify` 编译链等能力完全用不上，引入后净增体积与认知成本
- ✅ 大量文案位于 script 侧渲染函数（TanStack 列定义、toast、Zod 校验、标签映射），直接用 `t()` 比 `$t()` 模板指令 + `useI18n()` 组合更直接，也避免 `vue-i18n` 的 `globalInjection` / `legacy` 模式选择
- ✅ 解析语义完全可控：`{param}` 命名插值 + `active → en → key` 三段回退，行为可用 20 行代码讲清
- ✅ `t(key, params?)` 的 API 形状与 `vue-i18n` 兼容，日后真需要复数/日期能力时迁移成本可控
- ❌ 缺少社区生态：复数、日期、数字格式化、`<i18n-t>` 组件等需自行实现
- ❌ 无 `vue-i18n` 的 SFC `<i18n>` block 与构建期提取，key 只能手工维护（由 `check-i18n.mjs` 的 dead-key 报告部分补偿）

### 默认语言 zh 与 en 作 canonical 源

`DEFAULT_LOCALE = "zh"`（既有用户是中文用户，升级后界面不得无故变英文）；字典的 canonical 源却是 `en.ts`——key 用稳定英文标识符（`common.save`、`providerList.columns.apis`），`zh.ts` 声明为 `Record<keyof typeof en, string>`。

**Trade-off**:
- ✅ key 与展示文案解耦：改英文措辞不动 key，改中文译文不动代码
- ✅ `zh.ts` 的类型绑定使漏译在 `vue-tsc` 阶段即失败，不会拖到运行时
- ✅ 默认 zh 保证存量用户升级后无感
- ❌ 默认语言与 canonical 源不同语言，新增文案时必须先写英文 key + 英文值，再补中文（步骤略绕，但换来了编译期齐平保证）

### 迁移期 `rawFallback` 阀值 vs 一次性替换

逐文件迁移期间（P1–P3），`t()` 曾带一个 `rawFallback` 参数：命中字典前先回退到原中文字面量，保证未迁移文件不出现语言退化。P4 拆除该参数，现签名为 `t(key, params?)`。

**Trade-off**:
- ✅ 迁移可分批落地，中间每个 commit 的界面都是完整的（不会出现「一半中文一半英文」的退化态）
- ✅ 拆除后 API 面收窄，`rawFallback` 不再是「永不触发」的死代码
- ❌ 迁移期间多一个参数与一条回退分支，且需要一次专门的拆除变更（P4）

### 防回潮门禁（check-i18n.mjs）vs 仅靠 code review

`just ui-i18n-check` 在 `verify-ui` 链路中强制检查：a) en/zh 键集合一致；b) 每 key 的 `{param}` 占位符集合一致；c) 花括号合法；d) `src/**/*.{ts,vue}` 无 CJK 字面量（`src/lib/i18n/` 整目录与注释行跳过）；e) dead key 仅报告不失败。

**Trade-off**:
- ✅ 「新增硬编码中文」这一最常见的回潮被机械拦住，不依赖 review 注意力
- ✅ 占位符齐平能拦住「`{name}` 在 zh 里写成 `{n}`」这类只在特定语言下崩的 bug
- ✅ 无依赖、纯 node 脚本（`node --experimental-strip-types`），与前端测试同一运行器
- ❌ CJK 扫描依赖「注释行」启发式（trim 后以 `//`、`/*`、`*`、`<!--` 开头），非标准格式的注释会误报，只能改写注释
- ❌ dead-key 只报告不失败，未使用的 key 仍可能积累（刻意保守，避免误删仍被动态拼 key 引用的条目）

### 401 集中处理 vs 逐请求拦截

`connection.ts` 的 `handle401()` 由各 store 在 catch 块中主动调用，而非通过 axios interceptor 全局拦截。

**Trade-off**:
- ✅ 各 store 在 catch 路径显式调用 `handle401()`，调用点明确、可追踪
- ✅ 避免了 axios interceptor 在 `connect()` 流程中误触发（连接阶段本身就是验证 API key）
- ❌ 每个 store 的每个 catch 分支都需要写 `if (e.response?.status === 401) handle401()`，存在遗漏风险

### API 类型三层：`ApiKind` / `ProtocolApiKind` / `ChatIrApiKind`

`sag-ui/src/types/api.ts` 把「有哪些 API 类型」与「哪些类型能当 chat 翻译目标 / 探针目标」拆成三层：

- `ApiKind` 是全集：`chat_completions` / `responses` / `anthropic_messages` / `image` / `systemone`。用于「目录」场景——架构编辑的 `API_KIND_ORDER`、Providers 列表的 `apis` 过滤下拉、模型 tab 的标签映射；任何 provider 都可以声明其中任意节点。
- `ProtocolApiKind` 是 chat IR 子集：`Exclude<ApiKind, "image" | "systemone">`。用于「可探针 / 可作 chat 翻译目标」的场景——`PROBE_KIND_ORDER`（`ProtocolApiKind[]`）与 `defaultProbeKind` 的兜底取值域都在这个集合里；`defaultProbeKind` 的 `fallback` 参数类型仍是 `ApiKind | null`，对 `systemone` / `image` 的排除由运行时守卫（`!== "image" && !== "systemone"` + 末尾 `find` 兜底）完成，不依赖类型层。
- `ChatIrApiKind = ProtocolApiKind` 是语义别名：用于路由的 `fallback` 字段。fallback 只在 chat IR 协议之间选择，`image` 与 `systemone` 都不是合法值（后端校验同口径硬拒 `fallback = "systemone"`）。

**Trade-off**:
- ✅ 「目录全集」与「能力子集」在类型上分开：新增一个非 chat-IR 协议时 `ApiKind` 扩展即可，探针 / fallback 的取值域由 `Exclude` 与别名自动收窄，漏改的消费点会在 `vue-tsc` 阶段暴露
- ✅ `ChatIrApiKind` 保留别名而非直接复用 `ProtocolApiKind`：调用点能读出「这是 fallback 的取值域」这层语义，而不只是一个技术性的 chat 协议集合
- ❌ 两个名字都以 `ApiKind` 结尾，容易混淆；改消费点前必须先确认它要的是「全集」还是「chat IR 子集」

### localStorage 连接 TTL 30 天 vs 永久/会话存储

**Trade-off**:
- ✅ 30 天过期避免了"永远记住但 API key 已失效"的静默失效——过期后用户重新连接到 `/connect` 页面
- ✅ `savedAt` 时间戳精确控制 TTL，跨会话不变
- ❌ 高频使用场景下每 30 天需要重新输入连接信息

### 乐观删除 + 回滚 vs 等待服务端确认

`deleteProvider()` 先将 provider 从列表中移除，API 调用失败后再恢复 `oldProviders`。

**Trade-off**:
- ✅ 删除操作即时响应，UI 不会因网络延迟卡顿
- ✅ 失败时回滚到旧列表，用户无感
- ❌ 删除期间如果 API 成功但列表未刷新（其他数据变更），回滚逻辑只会恢复本地快照（实际上 `fetchRoutes()` 在成功后触发刷新，副作用可控）

### 路由策略字段：只有格式校验 + 三条组合规则，其余留给后端

（本节为 0009 修订后的实态；原口径「组合规则完全留给后端」见 [0009 changefile](changes/0009-session-affinity-pins-and-log-session-column.md) 与 requirements.md 里保留的旧条目。）

`RouteAddForm` / `RouteEditForm` 校验两个会话参数的**格式**（TTL `^\d+$`、容量 `^[1-9]\d*$`），且仅当 `strategy === "session_sticky"` 时生效；另加三条对象级 `.refine`，与后端 `sag-config/src/config.rs` 的 `validate_routes` 等价：

| 组合 | 错误挂载字段 | i18n key | 通配判定来源 |
|------|-------------|----------|-------------|
| `model_name = "*"` × `session_sticky` | `strategy` | `routes.form.wildcardSessionStickyUnsupported` | 新建：`model_name`，空时回退到首个 target 的 `real_model`；编辑：`props.route.model_name` |
| `session_sticky` × `pipeline = "image"` | `pipeline` | `routes.form.imageSessionStickyUnsupported` | — |
| `session_sticky` × `pipeline = "systemone"`（0016） | `pipeline` | `routes.form.systemoneSessionStickyUnsupported` | — |

其余组合规则（容量为 `0` 等）仍不在前端复现，提交后由 `GatewayConfig::validate` → `validate_routes` 拒绝，400 消息经表单顶部错误条原文展示。

### pipeline 三值与互斥字段（0016）

`Pipeline` 为 `"chat" | "image" | "systemone"`（与后端 serde 名逐字对齐），两个表单的 schema 都写 `z.enum(PIPELINES)`，不再手写字面量数组。`pipeline` 决定三个字段的显示 / 清空 / 载荷，规则一律从 `lib/routePipeline.ts` 取，组件只做绑定：

| 字段 | 显示 / 可编辑 | 切到其它 pipeline 时 | 提交形态 |
|------|--------------|---------------------|----------|
| `api_endpoint` | 仅 `image` 显示输入框（`showsApiEndpoint`） | 离开 image：输入框清空（`pipelineSwitchReset` → `api_endpoint: ""`） | 创建：非 image **省略 key**（`createEndpointField` → `{}`）；编辑：非 image 发**显式 `null`**（`updateEndpointField`，triple-state 的「清除」） |
| `strategy` | 总是显示；`session_sticky` 选项在 `systemone` 下 `disabled` | 切到 `systemone` 时若当前为 `session_sticky` 则强制回退 `sticky_failover` | 正常提交；由第三条 `.refine` 兜底 |
| `session_ttl_secs` / `session_max_entries` | 仅 `session_sticky` 显示 | 切到 `systemone` 时两个输入一并清空 | 仅当 `strategy === "session_sticky" && supportsSessionSticky(pipeline)` 时并入 payload，否则**永不下发** |

`.refine` 是兜底而非主路径：`pipelineSwitchReset` 覆盖正常交互（切换时改字段），`.refine` 覆盖绕过 `onPipelineChange` 的程序化设值。两处都不得退化为「只靠后端 400」。

**Trade-off**:
- ✅ 三条最容易踩、且**无法从配置上修复**的组合（通配路由的 space 键域无界、image 与 systemone 管线不做会话写回）在表单里就地拦住，不再多一次 400 往返
- ✅ 前端文案能说清「该换成什么」：通配提示改为「为每个模型单独配置路由，或改用其他策略」，image 提示列出可用策略（后端 400 只报违规事实）
- ✅ 仍只镜像三条规则：其余约束仍单源于后端，不会因前端漏同步而产生「前端放过/后端拒绝」以外的两套真相
- ❌ 规则有了两个实现（Rust + Zod refine）：后端放宽或收紧时前端必须同步修改，否则会出现「前端拒绝、后端已放宽」——缓解手段是三条 `.refine` 旁写死对应的后端出处注释
- ❌ 通配判定未做 `trim()`：`model_name = " * "` 这类首尾空白的值前端会放过（后端仍会拒），已作为已知 minor 记在 0009 的评审结论里
- ❌ 两个表单的错误渲染风格不一致：新建表单用 `FieldError`（与其它字段一致），编辑表单的 pipeline 字段用内联 `<p class="text-destructive">`，也是已知 minor
- ✅ 前端仍只拦「输入框里根本打不出合法值」的形态（非整数、负容量）与上述三条组合，其余不插手
- ❌ 其余组合（容量为 `0` 等）仍然要提交后才知道非法，错误消息为后端原文（英文、带配置路径），比这几条的前端文案生硬；由 session-sticky 的说明行（hint）部分补偿上下文

### 新建供应商表单：校验、错误定位与保存锁定

表单原先用 `default-value` 驱动一个非受控 Tabs，面板随 tab 卸载，校验逻辑（`apisEditor.value?.validate()`）因此与「用户此刻看哪个 tab」耦合成同一个开关：切走即跳过校验、也丢掉 `ApisEditor` 的原始草稿。0017 把三件事拆开：**校验范围**（永远完整的客户端校验）、**面板生命周期**（常驻）、**错误落点**（切 tab + 聚焦）。

**Trade-off**：
- ✅ 校验不再依赖 DOM 当前状态：`ApisEditor` 常驻，`validate()` / `focusFirstInvalid()` 在任何 tab 上都能拿到；`unmount-on-hide=false` 之上再叠 `force-mount` + `data-[state=inactive]:hidden`，显隐退化成类切换，`revealTab()` 只需一次 `nextTick` 就能聚焦（只用 `unmount-on-hide` 时 reka `Presence` 的 MOUNT 要等一次 `nextTick` 才 dispatch，聚焦会打在仍 `display:none` 的面板上而静默失效）
- ✅ 草稿的**原始字符串**是唯一真相：`model_overrides` 的非法 JSON 在 `draftsToCatalog` 里被丢弃，回切 tab 若从 `apis` catalog 重建就会静默删掉用户输入；面板常驻后校验针对草稿，`apis` 只作为提交载荷
- ✅ 错误有落点：`onSubmitInvalid` 覆盖 TanStack 侧的名称校验（它失败时 `onSubmit` 根本不跑），其余错误在 `onSubmit` 内 `await revealAndFocus(tab, focus)`，定位不到时聚焦 `role=alert` 横幅，避免「界面毫无反应」
- ✅ 校验与「控件是否挂载」解耦：`firstSectionProblem()` 是 `validate()` 与 `focusFirstInvalid()` 的**同一个**迭代，section 的 `timeout_secs` / `chunk_timeout_secs` / `ttfb_timeout_secs` 与基础 tab 的 `timeout_secs` 都经 `lib/provider-timeout.ts` 判定，因此折叠的高级块里留下的 `1.5`、以及原生 `min` 拦不住的负数都不会被提交
- ✅ 两个表单的超时字段都改文本输入（`type=text` + `inputmode=numeric`），不再依赖原生约束校验：`type=number` 对半截输入（`1e`）只暴露空 `.value`，折叠高级块卸载控件后草稿就变成「未填」，而原生 `invalid` 在隐藏面板里还无法聚焦（只剩一条 `not focusable` 控制台错误）。文本输入保真 + 纯函数判据后，两个表单内都没有任何 `type=number`，`@invalid.capture` 这类揭示逻辑随之删除（死代码）
- ✅ 编辑表单同一口径（0018 反案）：`ApisEditor` 的 `rawTimeoutInputs` 由 Add 与 Edit 都开启，Edit 的基础 `timeout_secs` 也改成原文 + `provider-timeout.ts` 判定；`apis-catalog.ts` 的投影不变（`Number(trimmed)`，故 `1e3` → `1000` 仍随整目录回写落进 `PUT`）。停在模型 tab、隐藏 API 面板或折叠高级块时，畸形原文仍被拦下并给出可见横幅（无 `PUT`），不会再被当成「未填」而静默丢掉已配置的超时
- ✅ 保存是弹框的独占期：`adding` 同时关掉 Cancel / 提交 / 关闭图标、桌面 `escape-key-down` / `pointer-down-outside` / `interact-outside` 与移动端 `dismissible`，并在 `onOpenChange` 兜底；延迟失败落地时表单仍在，错误与草稿都可见
- ❌ 四个面板全部提前挂载：对话框一打开就构造 `ApisEditor` / `ModelManager` / 探针面板（`useProviderProbe` 的 `onMounted` 清空上游模型列表在打开时即执行），比按需挂载多一点初始工作
- ❌ 常驻面板意味着隐藏 tab 里的超时草稿也会参与校验，因此判据不能依赖控件是否挂载（`firstSectionProblem` 只看草稿原文）
- ❌ 只认一次校验中的第一个非法控件（`invalid` 会在一次校验里逐控件触发，未加闸时会按最后一个非法控件切 tab，与 `reportValidity()` 的目标错位）
- ❌ 超时字段的判据从「非负有限数」收紧为后端的「正整数且能放进 `u64`」：与原生 `step` 校验同源，但必须自己实现（原生校验只覆盖已挂载的输入框，折叠的高级块里没有控件可校验），且文案要按字段分开

### 隐私设置：显式保存 + 已确认/草稿双份 vs 即时写

`PrivacyForm` 把「最近一次服务器确认的配置」与「局部草稿」分开放：开关、模式、词表、正则、盐值输入都只改草稿，只有「保存更改」会 `PUT /api/config`。

**Trade-off**:
- ✅ 模式 × 检测器 × 还原是一组互相约束的语义，逐项即时写会让中间态（先关掉邮箱再切 `block`）瞬间作用于线上请求
- ✅ 失败时保留刚敲的内容、展示最后一次确认的配置，与 Provider 启停这类单字段即时写语义区分开
- ❌ 与 Provider 启停的即时生效相比多一步「保存」，也放弃了「单份状态直接绑定 store」的简化实现
- ❌ 必须自行维护 dirty / 撤销 / 保存中锁定，表单状态明显比受控单字段复杂

### 草稿只存在组件内 vs 全局 store / localStorage / URL

草稿由 `privacyConfig.ts` 的纯函数生成，保存在 `PrivacyForm` 局部状态；`gatewayConfig` store 只存服务器快照。

**Trade-off**:
- ✅ 新盐值是明文敏感输入：不进 Pinia、不进 localStorage、不进 URL、不写日志，离开 `/settings` 路由（或刷新）即随组件销毁
- ✅ settings 内 tab 间切换保留草稿、未保存盐值与字段错误；重进 `/settings`（或刷新）才以确认快照重建草稿，「无路由离开拦截」的行为可预测
- ❌ 关闭 `/settings` 或刷新会丢掉未保存编辑，无恢复路径；多入口共享同一份未保存状态也不可能

**force-mount 说明**：privacy 的 `TabsContent` 带 `force-mount` + `data-[state=inactive]:hidden`。reka Tabs 默认卸载非激活面板，`force-mount` 让组件实例（含 `draft` / `newSalt` / 字段错误）跨 tab 切换存活；其 `present = forceMount || isSelected`，非激活面板不再自动加 `hidden`，故用主题类补上（仍在 DOM 内 `display:none`、不占布局）。相邻 tab 无此设置，属 privacy 专属行为。

### 客户端只判必填 vs 复刻 Rust regex 语法校验

`validatePrivacyDraft` 只对 `kind` / `pattern` 做 `trim()` 判空并返回 `{rowId, field, code: "required"}`，不编译表达式。

**Trade-off**:
- ✅ 表达式终审在 `validate_privacy`（Rust regex 方言，无 lookaround / 反向引用）；JS `RegExp` 不是同一方言，前端预校验会同时造假阴性与假阳性
- ✅ 错误按行 id 定位（`kind` 允许重复），不依赖 kind 唯一或数组下标文案
- ❌ 非法表达式要等一次 400 才知道；由 `regexDialectNote` 与后端 `privacy.custom_regexes[i]` 原文错误部分补偿

### 盐值只写不回显 vs 快照携带完整配置

`PrivacyConfigSnapshot` 只有 `salt_configured: boolean`；`UpdatePrivacyConfigPayload.salt` 空字符串时整个字段不下发，非空按字面（含空格）替换。

**Trade-off**:
- ✅ 任何响应 / 表单 / 日志都不出现盐值内容，只写字段不会变成新的泄露面（同一口径见 privacy `0003`）
- ✅ 「空串不发」与服务端「未传 / null / 空串都保持」的语义对齐，UI 不会误触清空
- ❌ 用户无法核对当前盐值，也没有清空入口（只能改 TOML）；「留空保持不变」刻意不表达显式清空

### 会话 pin 浮层：共享 store + 客户端按 model 过滤 vs 每行独立 state

`sessionAffinity` store 是单例：浮层打开时 `fetchEntries({ model })` **只替换 store 的 `entries` 里该 model 的桶**（`mergeSessionEntries`），组件再按 `model === props.model` 过滤出自己那一行要显示的条目（`rows`）。`generation` token 按 scope 记（`Map<scope, number>`），保证「后发请求先返回」不会把旧 entries 写回，且陈旧响应只影响自己那个 scope。

0012 把「看」与「改」拆开后，hover 预览复用**同一个**共享 store 快照：`ensureFresh()` 需同时满足「距上次拉取完成满 `HOVER_REFRESH_MS`（3000ms）」与「本行 scope 无在途请求」（`loadingForModel(store.loading, props.model)` 为假）才 `refresh()`，点击打开浮层则无条件重新拉取。

**Trade-off**:
- ✅ 一个请求面 + 按 scope 记账的 `loading` / `errors` 映射，不需要为每一行路由创建一个 store 实例或用 `provide/inject` 做作用域
- ✅ `generation` token 同时覆盖 `entries`、`errors[scope]` 与 `loading[scope]` 的写入：慢的旧请求既写不进 entries，也不会把新请求的 loading 提前关掉，而且只丢自己 scope 的状态
- ✅ 单 model 拉取只换自己那一桶：「A 行刷新把 B 行刷成空」不会发生。0012 返工前的整体覆盖会让 hover 相邻行即可复现——行 B 的响应把行 A 的条目刷掉，A 假「无 pin」、已打开的浮层被清空且不自愈
- ✅ 失败不清空：拉取失败只写 `errors[scope]`，行上仍显示上一次成功的 pin 列表（失败 ≠ 空列表）；重试启动也不清旧错误，避免重试期间闪一次 loading / 空态
- ✅ 错误与 loading 面都按作用域收窄：`errors[scope]` / `loading[scope]`（`scope` = `params.model ?? ""`），组件用 `errorForModel()` 与 `loadingForModel()` 只取自己 scope 的那条，因此「行 B 失败 / 在飞」不会让行 A 变成 B 的错误文案或转圈（初版是全局单槽 + error 优先于 rows，属同一失效类别）
- ✅ hover 预览不引入第二个数据面：指针沿一列路由扫过只会在节流窗口外、且本行无在途请求时发请求，破坏性动作仍只在点击后的浮层里（预览不含清除入口）
- ❌ 过滤是客户端兜底而非作用域隔离：若将来允许同时打开多个浮层，必须改成 per-model 的 state 映射（或给 popover 传 `key` 强制重建）
- ❌ 预览 Tooltip 只能受控：reka-ui 的 `disabled` 会卡死 hover 重开，改用 `:open` 后失去 grace area（指针移进内容即关闭）与 delay（预览即时出现）
- ❌ 跨模型空间会瞬时陈旧：按 `key` 删除会连带删除其它空间里的同 key pin（`DELETE { key }` 不区分 space），但其它浮层已加载的条目要等下次打开才更新
- ❌ 节流窗口内看到的可能是 ≤3 秒前的数据：hover 预览是「顺手看一眼」的近似值，需要当下状态时点击打开浮层（后者总是重新拉取）；代价换指针扫过整列时不按行发请求

### 实时在途计数：`fetch` + `ReadableStream` 自读 SSE vs `EventSource`

`EventSource` 无法附加请求头，而 `/api/*` 需要 `Authorization: Bearer`。`lib/sse.ts` 用 `fetch`
自读字节流并自己做分帧与重连，因此认证、退避、停止语义全部可控。

**Trade-off**:
- ✅ 能带认证头（`Authorization` 来自 axios 默认头，`x-api-key` 来自 connection store）
- ✅ 401/403 可结构化地交给共享 `handle401()` 并**停止重连**；`EventSource` 只会不透明地自动重连，刷错的 key 会让页面永远停在「重连中」
- ✅ `stop()` 能真正 abort 在飞请求与待触发的重试定时器，不留下僵尸连接
- ✅ 分帧器可单测（node test runner 不需要浏览器）：跨 chunk 的 CRLF、`flush()` 尾帧、多行 `data` 都能钉住
- ❌ 得自己实现规范里的一小块（分帧 + 退避），且 `Accept` 必须写在请求头 spread **之后**——axios 默认头里的 `Accept: application/json` 会盖掉 SSE 握手头（已由测试钉住）
- ❌ 无浏览器原生「自动重连 + Last-Event-ID」语义，本端点每帧都是全量快照，因此刻意不使用 `Last-Event-ID`

### 全量快照替换 vs 增量合并

后端每帧都推完整快照，store 只做整体替换（`applySnapshot`），并在同一处清除 `stale`。

**Trade-off**:
- ✅ 丢帧、乱序、重连都不需要补偿逻辑，快照幂等
- ✅ `stale` 的清除点只有一个（收到新快照 = 界面与网关重新一致的唯一证据），不会出现「连上了但还标着旧数据」
- ✅ 断线时保留快照而不清零：重连中的面板显示 `0` 会误报「没有在途请求」
- ❌ 每帧的渲染开销随活跃 route 数增长（数十条量级可忽略）
- ❌ 无法用 `seq` 做局部更新，未来若改成增量事件需要同时维护两套消费路径

### TanStack Table vs shadcn-vue Table

ProviderList 和 RouteList 使用 TanStack Table，LogsPage 和 AnalyticsPage 使用 shadcn-vue Table 组件。

**Trade-off**:
- ✅ TanStack Table：需要排序、复杂列定义（如 Status Switch、Actions 按钮组）、动态 cell render 的场景，TanStack 的 `createColumnHelper` + `h()` render 函数更灵活
- ✅ shadcn-vue Table：纯展示型表格（Logs 15 列、Analytics Stats/Cache），用 Vue 模板 `<Table>` → `<TableHeader>` → `<TableBody>` 更直观、更少 boilerplate
- ❌ 两套表格系统增加了认知负担——需要知道什么时候用哪个。但决策规则简单：需要排序或复杂交互 → TanStack；纯展示 → shadcn-vue

### Chart.js CSS 变量解析 via DOM Probe Element

`useChartTheme` 通过创建隐藏 `<span>` 元素、设置 `style.color = var(--chart-N)`、读取 `getComputedStyle()` 来解析 CSS 变量为 `rgb()` 字符串，供 Chart.js 使用。

**Trade-off**:
- ✅ Chart.js 原生不支持 CSS 变量引用，probe element 是最小侵入的桥接方案
- ✅ 主题切换时通过 `watch(isDark)` + `requestAnimationFrame` 自动重新解析，图表配色跟随主题
- ❌ 每次主题切换时创建和销毁 8 个 DOM 元素（一次性开销，可忽略）

### 分页 sentinel row（limit+1）vs 总数计数

`fetchLogs` 请求 `limit + 1` 行，若返回行数 > limit 则 `hasMoreLogs = true`，多余行裁剪。

**Trade-off**:
- ✅ 避免"恰好满页时误显示 Next 按钮，点击后空结果"的 bug——sentinel row 精确判断下一页是否存在
- ✅ 无需后端额外提供 `total_count` 字段
- ❌ 每页多请求 1 行，网络开销可忽略

### 纯 Tailwind CSS 响应式 vs JavaScript 媒体查询

大屏幕优化计划中的全部响应式效果通过 Tailwind 的 `xl:` 和 `2xl:` 前缀实现，不使用 `window.matchMedia()` 或 `useMediaQuery`。

**Trade-off**:
- ✅ 零 JavaScript 开销，样式在构建时确定
- ✅ Tailwind 断点与框架无关，无需在 Vue 组件中管理媒体查询生命周期
- ❌ 无法根据视口动态切换组件行为（如移动端折叠侧边栏）——这类场景统一交给 `useResponsiveModal`（弹框形态）与 `AppLayout` 的 `useMediaQuery`（侧边栏），两者共用 768px 断点

### Dialog/Drawer 双轨弹框（useResponsiveModal）vs 纯 Dialog

移动端（<768px）的弹框一律渲染为底部抽屉，桌面端保持 Dialog。映射集中在 `useResponsiveModal` composable，组件只写 `<component :is="Modal.Root">`。

**Trade-off**:
- ✅ 移动端获得全宽、内部可滚动、可下拉关闭的容器，长表单不再被软键盘挤到只剩半个屏幕
- ✅ 断点与组件映射单点定义；新增弹框只需一行 `const { Modal } = useResponsiveModal()`
- ✅ `sag-ui/src/components/ui/` 原语零修改，`shadcn-vue add --overwrite` 不会冲掉定制
- ❌ `<component :is>` 下 vue-tsc 失去 props/emits 类型检查，`@update:open` 回调必须提取为显式 `(v: boolean)` 具名函数
- ❌ 引入 vaul-vue 到共享 chunk：`useResponsiveModal` 被路由页导入后，Drawer 不再只随 Provider 表单按需加载（构建产物中该 chunk 约 211 kB / gzip 55 kB）
- ❌ 移动端会出现抽屉套抽屉（Provider 弹框内点 Create route），vaul 支持嵌套，但手势层级变多

### cnfast vs clsx + tailwind-merge

使用 `cnfast` 作为 `cn()` 工具函数，而非社区常见的 `clsx` + `tailwind-merge` 组合。

**Trade-off**:
- ✅ 编译时优化，零运行时开销
- ✅ 与 Tailwind CSS v4 深度集成
- ❌ 社区生态较小，遇到问题时参考资料少于 `clsx`/`tailwind-merge`

### 固定高度布局 vs 整体页面滚动

`<main>` 从 `overflow-y-auto`（整体滚动）改为 `overflow-hidden`（页面固定高度，容器内滚动）。

**Trade-off**:
- ✅ 页面标题、筛选栏、统计卡片始终可见，用户滚动表格时不会丢失上下文
- ✅ 侧边栏导航和底部状态栏始终可交互，无需滚回顶部
- ✅ Logs 分页控件固定在表格下方，翻页操作无需滚到底部
- ❌ 每个页面需要显式管理固定区域和滚动区域的分割（`shrink-0` / `flex-1 overflow-y-auto`），增加模板复杂度
- ❌ 嵌套 flex 容器在极端内容量下可能有性能开销（但 SAG UI 的数据规模下可忽略）

选择固定高度布局是 pragmatic 的选择——SAG 管理面板的核心场景是浏览大量 Provider/Route/Log 数据，保持筛选条件可见比更简单的实现更重要。

### Table.vue 包裹 div 的 overflow-auto：作为滚动容器 vs 放在 tbody

shadcn-vue 的 `<Table>` 组件渲染结构为 `<div class="overflow-auto">` 包裹 `<table>`。这个 `<div>` 是表格内容的滚动容器，`position: sticky` 相对于此容器定位。

**设计选择**：将 `overflow-auto` 保留在 `<Table>` 的包裹 div 上，外层容器仅提供高度约束（`h-full` / `min-h-0 flex-1`），不设 overflow。滚动发生在 Table 包裹 div 内部，sticky 表头相对于此容器固定。

**Trade-off**:
- ✅ `<thead>` 的 `position: sticky; top: 0` 天然相对于 Table 包裹 div 的滚动视口，无需额外 DOM 层级
- ✅ 列宽由原生 `<table>` 布局自动同步（`<thead>` 和 `<tbody>` 处于同一 `<table>` 内），不破坏列对齐
- ✅ 滚动条出现在表格容器内部，表头在视觉上位于滚动区域上方
- ❌ Table 包裹 div 的 `overflow-auto` 会成为 sticky 的 nearest scrolling ancestor——若外层容器也设 `overflow`，sticky 会被外层拦截，表头无法固定
- ❌ 不能将 `overflow-y-auto` 直接放在 `<tbody>` 上——这会迫使 `<tbody>` 变成 `display: block`，破坏 `<thead>`/`<tbody>` 之间的原生列宽计算，需要手动对齐每列宽度

**核心约束**：外层容器（`rounded-lg border` div）必须**仅**提供高度约束，**不得**设置 `overflow-auto`。若外层有 overflow，它会创建新的滚动上下文，Table 包裹 div 的 `overflow-auto` 将不再成为 sticky 的参照点——表头随内容一起滚动。

## 不变式

- **路由守卫链路**：`/connect` 始终可以直接访问；其他路由必须通过 `loadConnection()` → `validateConnection()` 验证链。导航守卫中 `RouterView` 永不卸载（Loading overlay 用 `v-if` 叠加，而非 `v-if/v-else` 切换）
- **axios Authorization header**：全局 `api.defaults.headers.common.Authorization` 由 `setBearer()` 唯一写入，各 store 不自行设置。`connection.ts` 的 `loadConnection()`、`connect()`、`disconnect()`、`handle401()` 是仅有的四个调用点
- **日志分页 offset 不变式**：`logsOffset` 仅在 `fetchLogs` 成功后由传入的 `filter.offset` 更新；失败时 `logsOffset` 保持不变（调用方无需回滚）
- **shadcn-vue 组件**：`sag-ui/src/components/ui/` 目录由 shadcn-vue CLI 生成，手动修改会在下次 `npx shadcn-vue@latest add` 时被覆盖
- **Pinia store 懒加载**：`connection.ts` 的 `connect()` 中使用 `await import("./health")` 和 `await import("./routes")` 动态导入，避免循环依赖
- **Chart.js 注册**：`ChartJS.register()` 在 `DashboardPage.vue` 的 `<script setup>` 顶层执行（模块加载时），非 `onMounted` 内
- **固定高度布局根约束**：`<main>` 必须为 `overflow-hidden`，不得出现 `overflow-y-auto`。若不遵守，整个页面将整体滚动，固定区域失效
- **页面 flex 列布局**：每个页面组件（Connect 除外）必须使用 `flex flex-col h-full` 作为根元素。固定区域用 `shrink-0`，滚动区域用 `flex-1 overflow-y-auto`。若忘记 `h-full`，flex-1 无法计算剩余高度
- **滚动容器内边距**：滚动容器内的 `space-y-*` 或 `gap-*` 间距必须在滚动容器内部生效，而非外部——否则间距会参与 flex 高度计算导致溢出
- **Logs 三区结构**：LogsPage 是唯一有三个区域的页面：固定头（筛选栏）+ 滚动体（表格）+ 固定尾（分页）。分页必须用 `shrink-0`，不能放在 `flex-1` 滚动区内
- **侧边栏 flex 分配**：侧边栏 `<nav class="flex-1">` 自动占满 header 和 footer 之间的剩余高度，不需显式高度计算
- **表格滚动容器层级**：表格所在的外层 `<div class="rounded-lg border">` 只能设置高度约束（`h-full`）+ `[&>div]:h-full`，不得设置 `overflow-auto` 或 `overflow-hidden`。overflow 必须由 `<Table>` 组件的包裹 div 处理。若外层也有 overflow，sticky 表头将相对于外层容器定位，而 Table 包裹 div 的 `overflow-auto` 会创建中间滚动上下文导致 sticky 失效。`<tbody>` 上不得设置 `overflow-auto` —— 会使 `<tbody>` 变为 `display: block`，破坏 `<thead>`/`<tbody>` 之间的原生列宽同步
- **sticky 表头**：所有使用 `<Table>` 的页面必须在 `<TableHeader>` 上设置 `class="bg-background/90 sticky top-0 z-10 backdrop-blur-xs"`。`bg-background/90` + `backdrop-blur-xs` 提供玻璃拟态效果，确保滚动时表头覆盖下方行内容且视觉层次清晰
- **弹框形态**：应用层模态必须经 `useResponsiveModal()`，不得在组件里直接引入 `Dialog*` / `Drawer*` 原语；断点固定 768px（`md`），且必须与 `AppLayout.vue` 的 `isMobile`、`SidebarProvider` 内部断点保持一致。Popover 类浮层（Combobox / SearchSelect / DateRangePicker）不适用该规则
- **抽屉内边距**：`DrawerContent` 无默认 padding，而 `DialogContent` 有 `p-6`。需要左右内边距的正文区写成 `px-4 sm:px-0`；若写成 `px-4 sm:px-6`，仅在它不属于 `DialogContent` 直接子元素时才不会与 `p-6` 叠成双重内边距
- **[&>div]:h-full 高度传递**：表格的外层 `<div class="rounded-lg border">` 使用 `[&>div]:h-full` 将高度约束传递给 `<Table>` 组件的包裹 div（`overflow-auto`），使其成为 sticky 表头的滚动参照点。不使用此模式时外层 div 不得设置 overflow，否则会创建多余滚动上下文导致 sticky 失效
- **Target 选择单位是 provider+model 对**：同一模型名在两个 provider 下是两个选项，集合键固定为 `provider\0model`（`optionKey`），不得用裸模型名作键。浮窗无法表示的行（provider 或 model 为空）必须原样保留，不得因未勾选而被删除
- **`providerModelsLoading` 由在途计数派生**：`routes` store 的 loading 标志是 `computed(() => providerModelsPending > 0)`，不得改回单一 boolean——浮窗会并发探测所有 provider，单一 boolean 会被先完成的请求提前清零
- **i18n 文案单一来源**：`src/**/*.{ts,vue}` 中不得出现中文字面量（`src/lib/i18n/zh.ts` 除外）。文案一律经 `t(key)` 获取，key 必须同时存在于 `en.ts` 与 `zh.ts`——由 `just ui-i18n-check` 在 `verify-ui` 链路强制
- **i18n 响应式绑定**：所有随语言变化的字符串必须在渲染/求值时重新调用 `t()`，不得在模块加载或组件 setup 时求值一次后缓存。具体形态：TanStack 列定义的表头一律写 `header: () => t(...)`（字符串头会在语言切换时冻结）；标签映射（如 `strategyLabels`）用 `computed`；TanStack Form 的 `validators` 用 `get validators()` getter 使 Zod schema 与其 `t()` 消息在校验时重建
- **locale 白名单**：`localStorage` 的 `sag-ui-lang` 值必须经 `normalizeLocale` 校验（仅 `en` / `zh`），脏值写回默认语言。`t()` 不得因持久化值异常而抛错
- **i18n 模块可在无 DOM 环境加载**：`index.ts` 不得在模块顶层触碰 `window` / `document` / `localStorage`——locale ref 懒建、`<html lang>` 同步放在 `installI18n` 的 `watchEffect` 内并对 `document === undefined` 提前返回，保证 node test runner 可直接导入
- **`analytics.v2.scopeTarget` / `logs.tooltip.ttft` 为刻意 verbatim 的技术 token**：zh 视图在迁移前也渲染同样的英文 token，两处字典值保持英文并在 `en.ts` 内注释说明，不视为漏译
- **图表库单独分包**：`chart.js` / `vue-chartjs` 必须落在 `vendor-chart` 组且 `includeDependenciesRecursively: false`。若后者保持默认 `true`，vue runtime 会被拖进该组、入口静态依赖它，chart.js 反而进首屏 preload，分包目标失效
- **`index.html` 不得引用不存在的静态资源**：`sag-ui/public/` 不存在，任何 `/xxx.svg` / `/xxx.ico` 式引用都会变成每次加载一个 404（内嵌服务下是 `text/plain` 的 404）
- **会话 pin 只展示前缀，删除用全量 key**：浮层与 Session 列展示 `shortSessionKey()` 的前 8 位，但 `title` 与 `DELETE /api/session-affinity` 的 body 必须用完整 32 位哈希。不得把截断值回传给删除接口（会静默删不到或删错）
- **`sessionAffinity` store 的 generation token 按 scope 记账**：`generations` 是 `Map<scope, number>`，`fetchEntries` 只有**本 scope** 最新在飞的请求可以写 `entries` / `errors[scope]`，也只能由它清 `loading[scope]`；陈旧响应只跳过自己 scope 的写入，不得连带丢弃其他 scope 的在途状态。修改时不得把 token 判定只加在 `entries` 上而漏掉 `finally` 里的 `loading` 清零
- **`fetchEntries` 只换自己那一桶，失败不清空**：成功路径必须走 `mergeSessionEntries(entries, data.entries, params.model)`——`model` 给定只替换该 model 的桶，`undefined` 才整体替换；失败路径只写 `errors[scope]`，不得把 `entries` 置空。理由：store 被所有行共享，整体覆盖会让 hover 过的行 B 把行 A 的数据刷掉（A 假「无 pin」、打开中的浮层被清空且不自愈），而把「请求失败」当成「没有 pin」同样会清掉仍然有效的展示
- **错误与 loading 按 fetch 作用域记账，他行失败 / 在飞不得影响本行（rows 优先渲染）**：store 的 `errors: Record<string, string>` 与 `loading: Record<string, boolean>` 键 = `params.model ?? ""`（`""` 为全量拉取）；启动 / 重试**不得**清 error（清了会让行在重试期间闪一次 loading / 空态），只有本 scope 成功才清 `errors[scope]`，失败只写 `errors[scope]`；组件（Tooltip 与 Popover 两处）必须按本行 scope 读取（`errorForModel(store.errors, props.model)`、`loadingForModel(store.loading, props.model)`）。在 `rows.length > 0` 时**必须始终渲染列表**，同 scope 的错误降级为列表下方非阻塞小字提示；只有 `rows` 为空时才走 loading → 同 scope error → 空态。理由：共享 store 用单槽 error/loading 且渲染链 error 优先于 rows 时，任一行 fetch 失败或在飞会用错误文案 / 转圈盖住所有行保留下来的 pin 数据——Tooltip 显示他行的错误文案且条数与列表自相矛盾，打开中的浮层也不自愈；这与「整体覆盖 entries」是同一失效类别
- **hover 预览的 Tooltip 必须受控，不得传 `disabled`**：`SessionAffinityPopover` 用 `:open="(hovering || focused) && !popoverOpen"` 自管显隐。reka-ui 的 `disabled` 会清空 trigger 的监听对象，而 `hasPointerMoveOpened` 只在 `pointerleave` 复位——popover 关闭后指针原地不动再 hover 永不重现预览。代价（已知权衡）：受控后没有 grace area（指针移进 tooltip 内容即关闭，长列表走浮层）、tooltip 即时出现（跳过 reka 的 delay）、Esc 关浮层后 reka 把焦点交还 trigger 时预览按焦点语义保留（移开指针不隐藏，失焦才隐藏）
- **`errorForModel` / `loadingForModel` 必须用 `Object.hasOwn` 判定**：`errors` / `loading` 都是普通对象，裸 `errors[model]` 与 `loading[model] ?? false` 都会走原型链——模型名恰好是 `constructor` / `toString` 时前者返回 `Function` 而不是 `null`（组件把函数体当错误文案渲染），后者返回非 `nullish` 的 `Function` 使 `?? false` 不生效（本行 loading 恒真、永远转圈）。两个取值函数对称地由 `lib/sessionAffinity.ts` 单点定义，组件不得回到裸取值
- **pin 清除后必须重拉 active targets**：`SessionAffinityPopover` 的两条清除路径成功后均 `emit("changed")`，由 `RouteList` 的 `onChanged` 调 `activeTargetStore.fetchActiveTargets()`。漏掉这步会让 Active Target 列在 pin 已清后仍显示旧目标
- **pin 浮层只在 session-sticky 行挂载**：`RouteList` 的 active target cell 用 `route.strategy === "session_sticky"` 判定后 `h(SessionAffinityPopover, …)`，其它策略必须为 `null`——否则无 pin 空间的路由会多发一次空查询
- **只读预览不得出现清除入口**：`SessionAffinityPopover` 的 `TooltipContent` 只读（标题 + 条数 + 三态 + pin 列表），清除按钮只存在于 `PopoverContent`。不得把逐条清除 / 按模型清空搬进 hover 预览——指针扫过时误点就会丢掉活跃会话
- **pin 活跃判定固定为 `expires_in_secs === null || > 0`**：由 `lib/sessionAffinity.ts` 的 `isPinActive()` 单点定义，Tooltip 与浮层的排序（`sortPins`）和置灰共用它。不得写成 `>= 0`：倒计时为 0 的 pin 已经过期，显示为活跃会让运维误判会话仍粘在该目标上。置灰强度固定为 Tooltip 行 `opacity-70`、浮层行 `text-muted-foreground opacity-60`（Tooltip 是反色底，`text-muted-foreground` 在上面对比度不足，只能调透明度）
- **hover 拉取必须节流 + 本行在途去重，浮层打开必须重拉**：`ensureFresh()` 的取数条件是「距上次拉取完成满 `HOVER_REFRESH_MS`（3000ms）」**且**「本行 scope 无在途请求」（`loadingForModel(store.loading, props.model)` 为假），任一不满足即直接返回；`watch(open)` 走的 `refresh()` 不受这两道闸限制。在途判定只能用**本行 scope 的键**：`loading` 是按 scope 的映射，拿整个映射当布尔恒为真（旧代码的 `if (store.loading) return` 会变成永不刷新），但也不得因此彻底去掉在途判定——慢请求未结算时连续 hover / focus 会并发排入重复请求。取数触发点固定为 `pointerenter`（过滤 `pointerType === "touch"`，否则触屏点按会弹预览）与 `@focus`（仅 `:focus-visible`，否则鼠标点击带来的焦点也会弹预览）——去掉节流会让指针扫过一列路由按行发请求；把浮层打开也纳入节流则可能展示 ≤3 秒前的陈旧 pin；漏掉键盘聚焦会让键盘用户永远停在占位态
- **pipeline 决定 `api_endpoint` 的载荷形态，创建与编辑不同**：创建（`CreateRoutePayload`）在非 image 时必须**省略** `api_endpoint` 键（该类型没有 `null` 形态），编辑（`UpdateRoutePayload`）在非 image 时必须发**显式 `null`**（triple-state：省略 = 保留，`null` = 清除）。两条路径由 `lib/routePipeline.ts` 的 `createEndpointField` / `updateEndpointField` 单点产出，组件不得手写 `pipeline === "image" ? … : …`——写成同一形态会在编辑时把旧的 image endpoint 留在配置里，或在创建时发出后端不接受的 `null`
- **`session_sticky` 与 systemone 互斥，三条防线同源**：`supportsSessionSticky(pipeline)` 为假时下拉项 `disabled`、切过来的当前值由 `pipelineSwitchReset` 回退 `sticky_failover`、对象级 `.refine` 拦提交。两条会话字段（`session_ttl_secs` / `session_max_entries`）在该 pipeline 下必须清空且不进 payload——后端 `dispatch_systemone` 丢弃 session write-back，发下去等于配置一个永远不生效的策略
- **实时在途计数只展示 `count > 0` 的 route**：`activeRouteCounts()` 过滤是单点定义，徽章行不得渲染零计数项；后端已删零计数键，前端过滤是纵深防御
- **首帧到达前不渲染徽章行**：`snapshot === null` 时整行 `v-if` 不成立。不得在没有快照时渲染「处理中 0」或「空闲」——那是把「未知」谎报成「没有流量」
- **断线保留快照并标 `stale`，不清零**：`markDisconnected()` 保留 `snapshot` 且 `stale = snapshot !== null`；`stale` 只能在收到新快照（`applySnapshot`）时清除。流断开时徽章置灰 + 「连接断开，重连中…」，不得归零
- **「空闲」需 `routes` 与 `total` 同时为零**：`RouteActivityBar` 的 `idle` 判定必须两者同时成立且 `!stale`。若一条 route 条目被解析丢弃，两个数字会不一致，此时必须显示「处理中 N」而不是自相矛盾地喊空闲
- **SSE 请求头顺序**：`Accept: text/event-stream` 必须写在 caller headers 的 spread **之后**。写成 `{ Accept: ..., ...headers }` 会被 axios 默认的 `Accept: application/json` 盖掉，握手失败
- **SSE 认证失败不得重连**：`isAuthFailure()` 判 401/403 → 先 `client.stop()` 再 `handle401()`，`onError` 直接返回。不得让 401 进入退避重试
- **`stop()` 之后零投递**：`consume()` 内每个 `onEvent` 调用前必须过 `running` 闸。一个在 `stop()` 之后才 settle 的 `read()` 不得把已卸载的面板重新点亮（会清掉 `stale`）
- **SSE client 不得放进 reactive state**：`createSseClient` 的实例是资源而非数据，存在 store 闭包里；放进 `ref` 会被 Vue 深度 proxy 包一层
- **Logs 会话筛选单一状态源**：Session 列点击必须走 `applySessionFilter()` → 写 `logsFilterSession` → `refreshLogs()`，与筛选栏内的会话过滤控件（空态内嵌输入框、有值内联显示 + 清空 X）、`clearSessionFilter()` 同源。不得为该列另建一套过滤状态（会出现控件与列不同步）
- **隐私表单三态不得降级为默认值**：初次 `GET /api/config` 未成功、或快照缺 `privacy` 时，`PrivacyForm` 只能渲染 loading / error+retry / unavailable，不得用 `createPrivacyDraft` 伪造一份 `enabled=false` 的表单（否则把未知当关闭）。grep：错误分支里不得出现 `createPrivacyDraft`
- **隐私草稿的纯函数不改入参**：`createPrivacyDraft` / `getPrivacyChanges` / `buildPrivacyPayload` 均不得写 `saved` / `draft`；payload 里的 `builtins`、`custom_regexes`、两个 `items` 数组必须是新对象。grep：`privacyConfig.ts` 除 `payload.salt = draft.newSalt` 外无对 `saved` / `draft` 成员的赋值，测试文件有 `pure helpers never mutate their inputs` 断言
- **未编辑的词表保留原字节**：`resolveWordList` 必须先用 `text === itemsToText(saved)` 判定；相等时返回 `savedItems.slice()`，否则才 `split`/`trim`/过滤空行。不得无条件拆分（会抹掉含换行的条目与重复项）
- **正则表达式不 trim**：`validatePrivacyDraft` 只用 `kind.trim()` / `pattern.trim()` 判空，`buildPrivacyPayload` 写 `row.kind` / `row.pattern` 原串；行身份只用 `id`（`saved-<i>` / `new-<n>`），不得用 `kind` 作 key
- **空盐值不下发**：`buildPrivacyPayload` 只在 `draft.newSalt !== ""` 时写 `payload.salt`；响应侧只有 `salt_configured`，不得出现 `salt:` 字段或盐值明文
- **保存中全局锁定**：`saving` 期间所有编辑控件与撤销 `disabled`，双击不得产生第二次 `PUT`；失败路径不得清空草稿或 `newSalt`
- **供应商表单保存期间锁定全部草稿入口**：请求在途（`ProviderAddForm` 的 `inFlight` / `ProviderEditForm` 的 `inFlight`）时四个 `TabsContent` 面板体必须整体 `inert`（滚动容器 `aria-busy`），tab 条不在锁内；`ApisEditor` 另以 `locked` prop 在 `addSection` / `removeSection` / `updateSection` / `onFallbackChange` / `onProbeBackfill` 丢弃写入。理由：payload 已在 `await` 前快照，锁定之后到达的编辑既不进请求、也不改变界面提示——不锁就等于静默丢弃；`inert` 只能拦住真实用户输入，异步回填必须自己有一道闸。grep：`ProviderAddForm.vue` / `ProviderEditForm.vue` 的四个 `TabsContent` 均带 `:inert`，`ApisEditor.vue` 的五个写入口均以 `draftLocked()` 早退
- **锁源必须是「请求在途」而不是「提交尝试」**：`inert` / `aria-busy` / `ApisEditor.locked` 只能绑 `inFlight`（`await store.addProvider` / `updateProvider` 期间），按钮禁用 / 关闭守卫 / 双击重入仍绑 `adding` / `saving`。理由：校验也在提交尝试内，若此时面板已 `inert`，`revealAndFocus` 的 `focus()` 会被浏览器拒绝（`inert` 子树不可聚焦），校验失败的提示就永远落不到字段上。grep：`:inert="inFlight || undefined"` 四处、`aria-busy="inFlight"`、`:locked="inFlight"`，且 `handleSubmit` / `onSubmit` 里 `inFlight` 只在 `await` 之前置真
- **校验聚焦必须校验真实 `document.activeElement`**：`revealAndFocus` 不得相信 `focusName` / `focusFirstApiKey` / `focusFirstInvalid` 之类“元素存在即成功”的返回值，必须要求 `document.activeElement` 落在目标面板内且不是面板本身，否则聚焦到常显的 `role=alert` 横幅。理由：隐藏面板、`inert` 子树、`display:none` 都会让 `focus()` 静默失败，而横幅是唯一保证可见的错误落点
- **探针不自动回填**：`ProtocolProbePanel` 只把结果写进本地 `results`，回填必须由用户点「回填 N 个协议」emit；因此保存期间的丢弃点是 `ApisEditor.onProbeBackfill`，不得改成自动回填
- **快捷路由名称锁单源**：`QuickRouteDialog` 的名称写入只能走 `applyRouteNameInput(current, incoming, creating)`（`creating` 为真时返回原值），输入框同时 `:disabled="creatingRoute"`。理由：`disabled` 只在下一次渲染生效，同一 tick 的击键会让弹框显示的名字与已发出的 `POST /api/routes` 分叉；guard 落在 `lib/quickRoute.ts` 便于单测
- **名称输入必须是完全受控的原生 `<input>`**：不得用 `ui/input/Input.vue`（它用 `useVModel(..., { passive: true })` 自持本地值）：父级拒绝写入时子组件本地值与 DOM 已变、而父值未变不会触发重渲染，原生值 / 子状态 / 草稿从此分叉，待定 POST 用旧名、界面显示新名、重试仍发旧名，被丢弃的文本还会在后续编辑中复活。被拒写入必须同时把 `input.value` 改回草稿值（草稿 = DOM = payload）；class 逐字镜像 `ui/input/Input.vue`，不改生成组件
- **超时判据单源**：`*_timeout_secs` 只能经 `sag-ui/src/lib/provider-timeout.ts` 判定（`parseTimeoutSecs` / `isValidTimeoutSecs` / `timeoutSecsValue`），组件不得自写数值判定。判据必须与 `apis-catalog.ts` 的既有投影（`draftToConfig` 的 `Number(trimmed)`）同源：**校验放过的原文，其投影必须就是那个值**（`1e3` 合法且 = `1000`），否则会出现「表单拦住、编辑表单却把它投成 `1000`」的两套口径。grep：`sag-ui/src/components/providers/ApisEditor.vue` 与 `ProviderAddForm.vue` 不含 `Number.isFinite` / `>= 0` 式判定
- **超时 target 与 message 同源**：`ApisEditor` 的 `validate()` 返回 `firstSectionProblem()?.message`、`focusFirstInvalid()` 用同一个 problem 的 `id`（`base-url-` / `timeout-` / `chunk-timeout-` / `ttfb-timeout-` / `fallback-radio-`），`advanced` 标记决定是否先展开高级块。grep：`firstSectionProblem` 被两处调用，不存在第二份逐字段判定
- **表单内非提交按钮必须显式 `type="button"`**：`KvEditor` 的行删除、`ModelManager` 的测试模型 / 创建路由 / 删除模型、`ApiKeyEditor` 的删除 key 都渲染 `<Button>`（默认 `type=submit`），少写就会在新建 provider 表单里触发整表单提交。grep：`grep -n 'type="button"' sag-ui/src/components/KvEditor.vue sag-ui/src/components/ModelManager.vue` 覆盖上述按钮
- **保存失败保留的边界是「连接仍有效」**：`ProviderAddForm` 只在 `adding` 期间锁定弹框，失败后保留草稿与横幅；401 不走这条路径——`stores/providers.ts` 的 `addProvider`/`updateProvider` 调 `useConnectionStore().handle401()`，清连接并跳 `/connect?reason=expired`，表单随页面卸载而丢弃临时草稿与 key。不得为此把 draft / api_keys 持久化到 localStorage 或跨 reauth 恢复
- **新建表单的 tab 面板必须常驻**：`ProviderAddForm` 的 `<Tabs>` 必须同时带 `:unmount-on-hide="false"`、每个 `TabsContent` 的 `force-mount` 与 `data-[state=inactive]:hidden`。grep：`grep -n "unmount-on-hide" sag-ui/src/components/providers/ProviderAddForm.vue` 命中，且四个 `TabsContent` 都带 `force-mount`——去掉 `force-mount` 后 `Presence` 的 MOUNT 晚一次 `nextTick` dispatch，`revealTab()` 之后聚焦会打在 `display:none` 面板上而静默失去焦点
- **`apis` 校验只认 `ApisEditor` 实例**：`onSubmit` 必须显式处理 `apisEditor.value === null`（拦截并提示，不得 `?.` 后继续提交）。grep：`ProviderAddForm.vue` 中出现 `if (!editor)` 分支，不存在 `apisEditor.value?.validate()` 的可选调用跳过
- **校验失败必须落到某个 tab 上**：所有客户端校验分支都要 `await revealAndFocus(<tab>, …)`；`validate()` 用到的每个字段在 `focusFirstInvalid()` 里必须有对应的定位分支（`base-url-<uid>` / `timeout-<uid>` / `chunk-timeout-<uid>` / `ttfb-timeout-<uid>` / `fallback-radio-<uid>` / `api-kind-select`），且 `focusFirstInvalid()` 与 `validate()` 的检查顺序一致
- **每个 tab 面板带 `data-tab-panel`**：`onNativeInvalid` 靠 `target.closest("[data-tab-panel]")` 决定揭示哪个 tab；新增 tab 面板时必须带上该属性，否则隐藏面板里的原生校验错误无法被揭示
- **两个表单都不得出现 `type=number` 超时控件**：Add 与 Edit 的基础 `timeout_secs` 与 `ApisEditor` 的三个 section 超时都必须是 `type=text` + `inputmode=numeric`（`raw-timeout-inputs` 两个表单都传），原始文本原样留在草稿里（`1e` 也算原文），并由上文判据在提交前拦下。grep：`grep -n 'type="number"' sag-ui/src/components/providers/ProviderAddForm.vue sag-ui/src/components/providers/ProviderEditForm.vue` 无命中；`grep -n 'raw-timeout-inputs' sag-ui/src/components/providers/ProviderAddForm.vue sag-ui/src/components/providers/ProviderEditForm.vue` 各命中一次
- **保存中封锁全部关闭路径**：`adding` / `saving` 为真时 `Modal.Root` 传 `dismissible=false`（移动端）、`Modal.Content` 传 `show-close-button=false` 且 `escape-key-down` / `pointer-down-outside` / `interact-outside` 一律 `preventDefault`，`onOpenChange(false)` 在待定期间直接返回。grep：`if (!v && adding.value) return` 与 `if (!v && saving.value) return`
- **路由确认的待定 POST 同样独占弹框**：`QuickRouteDialog` 在 `creatingRoute` 期间禁止 Escape / 遮罩 / 关闭图标 / 抽屉拖拽，成功后的 `update:open(false)` 只能关掉发起它的那一代弹框（页主持有的实例在连续打开时不会被旧结果误关）。grep：`if (!v && creatingRoute.value) return`
- **保存快照先于 `await`**：两个表单在 `await` 前取 `savedName` / `savedModels = [...enabledModels]` 快照，payload 与保存后的资格复判都用快照（Edit 未改动列表时即持久化列表的副本）；同时 `adding` / `saving` 期间把 `ProviderModelsTab` 的 `disabled` 传下去，锁定模型输入 / 添加 / 删除 / 快捷路由 / combobox。grep：`enabled_models: savedModels` 与 `enabledModels: savedModels`
- **Combobox 的 `disabled` 是完整契约，模型列表再加一道同 tick 闸**：仅禁用外层 trigger 不够——徽标内的移除按钮会另成可聚焦控件、已打开的弹层也不看 `disabled`。`Combobox` 必须在 `disabled` 时：移除按钮带 `disabled`、`removeItem()` / `handleSelect()` 早退、`watch(disabled)` 关闭已打开的弹层。两个表单不得用 `v-model:enabled-models` 直通，而要用 `@update:enabled-models="onEnabledModelsUpdate"`，在 `adding` / `saving` 时丢弃更新（子组件的 `disabled` prop 要等下一次渲染，同一 tick 的激活只能靠父级同步状态拦住）。grep：`grep -n 'props.disabled' sag-ui/src/components/Combobox.vue` 命中 `handleSelect` / `removeItem`；两个表单各有无守卫的 `onEnabledModelsUpdate`
- **就地保存提示随候选失效**：`ModelManager` 监听 `enabledModels`，被提示的模型不在列表里时清掉 `pendingSaveModel`；`confirmSaveAndContinue()` 与父表单的 `onSaveAndContinue()` 各自再验一次成员资格，因此空 allowlist 不能为一个已删除的候选续跳。grep：`props.enabledModels.includes(model)` 出现在确认与父级两处
- **一次提交最多一个 POST**：`handleSubmit` 开头必须有 `if (adding.value) return`，与按钮 `disabled` 正交（按钮禁用是渲染后的效果，同一 tick 内的重复 `requestSubmit()` 仍会进事件处理器）
- **key 删除不得提交表单**：`ApiKeyEditor` 的删除按钮必须显式 `type="button"`（共享组件，新建与编辑两个表单都依赖）。grep：`grep -n 'type="button"' sag-ui/src/components/ApiKeyEditor.vue`
- **基础 tab 网格按 `sm` 单列/双列**：`grid grid-cols-1 gap-4 sm:grid-cols-2`。`grid-cols-2` 在 375px 抽屉里会把「超时时间（秒）」行挤成 396px 滚动宽度；断点必须与 `isDesktop`（`min-width: 640px`）一致，不得改成 768px
- **隐私入口只经设置 tab 表**：`privacy` 在 `SETTINGS_TABS` 中紧跟 `auth`，`SettingsPage` 与 `SidebarNav` 均读同一常量；不得硬编码「隐私」导航项或新增顶级路由
- **快捷建路由资格只认持久化 provider**：`routeNeedsProviderSave` 的入参只能是已保存名称 + 已保存 `enabled_models`（Add 传 `null`，Edit 传 `provider.name` + `provider.enabled_models`），不得传表单里的 `enabledModels` 草稿、草稿名称或 `store.providers`（列表带 `?apis=` 服务端过滤）。grep：`ModelManager.vue` / `ProviderEditForm.vue` 里调用处只出现 `persistedProvider` 与 `provider.enabled_models`
- **保存后继续用「刚保存的目标」复核**：`ProviderAddForm` / `ProviderEditForm` 在 `await add/updateProvider` 成功后才用**发送出去的快照（名称 + `enabled_models` 副本）** 再跑一次 `routeNeedsProviderSave`，且目标必须仍在快照列表里（空列表不等于允许续跳），通过才 `emit("continueRoute")`；否则走原 `created` / `updated` 关闭
- **保存意图单次所有**：意图只能由就地「保存并继续」设置，并在一次提交内被取走（Add：`onSubmit` 开头 `takeRouteIntent()`，`onSubmitInvalid` 与 `submitForm` 的 `finally` 清空；Edit：`handleSubmit` 开头取走），校验 / API 失败后的普通保存不得延续旧意图。grep：`routeIntent.value = null` 同时出现在失败与结束路径
- **上下文保存必须跑同一份校验**：Edit 表单的四个 `TabsContent` 必须带 `force-mount` 且 `Tabs` 带 `:unmount-on-hide="false"`（基础 tab 的内容包一层 `grid` div，避免 `display` 类打架），使停在模型 tab 时 `apisEditor` 仍在、`validate()` 不被 `?.` 跳过；不得为该路径加「只保存 models」之类旁路
- **保存后继续的确认弹框归 `ProviderList`**：provider 弹框照常关闭（`showAdd=false` / `editingProvider=null`）后由平级 `QuickRouteDialog` 打开，不得依赖 `fetchProviders()` 的结果或过滤后的列表；直接可建时仍由 `ModelManager` 就地叠开，取消 / 成功后编辑草稿保持
- **路由确认不得双重 POST**：`QuickRouteDialog.confirmCreateRoute()` 开头必须有 `if (creatingRoute.value) return`（`disabled` 属性要等重渲染，同一 tick 连点仍会进事件处理器）

## 测试策略

SAG UI 的自动化测试只有单元层（node test runner，`pnpm -C sag-ui test` → `node --experimental-strip-types --import ./scripts/alias-loader.mjs --test "src/**/*.test.ts"`，`--import` 注册的 alias loader 使 `@/` 别名与无扩展名导入在无打包器环境下可解析）；仍无端到端测试（requirements.md 已标注「不包含：端到端测试」）。验证方式：

| 层面 | 方法 | 工具 |
|------|------|------|
| 单元测试 | `pnpm -C sag-ui test`（`routeNeedsProviderSave` 资格边界（未持久化 / 空名 / 空 allowlist / 命中 / 未命中）、`applyRouteNameInput` 名称草稿在待定 POST 期间丢弃写入 / 空闲直通 / 空草稿边界、i18n 边界/回退/键齐平/脏 locale、表单校验消息 locale 切换、activeTarget 边界、`shortSessionKey` 截断边界、`isPinActive` 存活性边界、`sortPins` 活跃顶置与组内 stable、`mergeSessionEntries` 按 model 换桶 / 全量替换 / 空桶 / 不改入参、`errorForModel` 按 scope 取值（同 scope 命中 / 他行 scope 不命中 / `""` 全量 scope 只被全量视图读取 / 空映射 / 原型链键 `constructor`・`toString` 不误命中）、`loadingForModel` 按 scope 取在途标志（同 scope 在飞为真 / 显式 `false` 保持 / 他行在途时本行为 `false` / 空映射 / 原型链键 `constructor`・`toString` 不误判为在飞、同名 own 键才是真在飞）、`sessionAffinity` store 行为（stub `api.get` 为 deferred 队列：全量拉取、按 model 换桶、失败只写本 scope 且保留数据、重试保留旧错误、`clearError` 只清匹配键、他行在途时本行 `loading` 为 `false`、陈旧响应不触碰 `loading` / `errors`、陈旧成功 / 陈旧失败被丢弃、并发 scope 互不写入）、SSE 分帧器（单帧 / 跨 chunk / 一 chunk 多帧 / 心跳注释 / CRLF / 多行 data / flush 尾帧与尾随孤立 CR）、`nextRetryDelay` 退避表、`headersFromDefaults` 只取字符串头、连接循环（头转发与 `Accept` 覆盖 / 断线重连 / `stop()` 中止与零投递）、`parseInflightSnapshot` 容错（非法 JSON / 非对象 / 缺 `seq` / 坏条目跳过 / 未知字段 / `total` 兜底 / 本地降序）、`applySnapshot` 整体替换与清 `stale`、`markConnected` / `markDisconnected` 保留快照、`activeRouteCounts` 只留 `count > 0`、`resolveSseUrl` 拼接） | node test runner |
| i18n 门禁 | `just ui-i18n-check`（`pnpm -C sag-ui run check:i18n`） | node + check-i18n.mjs |
| 类型检查 | `pnpm typecheck`（vue-tsc） | TypeScript 编译器 |
| 代码风格 | `pnpm lint`（oxlint）、`pnpm format`（oxfmt） | oxlint / oxfmt |
| 构建验证 | `pnpm build`（Vite） → `just build-test`（内嵌到 gateway 二进制） | Vite / Cargo |
| 全链门禁 | `just verify-ui` = `fmt-check` + `lint` + `typecheck` + `test` + `i18n-check` | just |
| 视觉验证 | 浏览器手动检查：1920×1080、2560×1440、1024×768、1366×768；弹框形态另需 390px（手机竖屏）与 700px（640–768 区间）；i18n 另需 en/zh 各过一遍 | Chrome DevTools |
| API 集成 | 通过 `scripts/test-env.py` 启动 gateway 测试实例，浏览器连接验证 | test-env |

隐私表单纯逻辑（`sag-ui/src/lib/privacyConfig.test.ts`，`pnpm -C sag-ui test`）至少钉住：

1. **首次加载为 clean**：`createPrivacyDraft` 后 `getPrivacyChanges` 返回空数组、`newSalt === ""`，draft 与 snapshot 双向深隔离（改 draft 不回写 snapshot）
2. **未编辑词表保真**：saved items 含换行项 / 重复项时同步草稿再取 changes 仍为空；编辑后才按行 trim + 忽略空行，其余顺序与重复保留
3. **regex 只判必填**：`kind` / `pattern` 全空白时返回 `{rowId, field, code: "required"}`（按行 id，重复 kind 不错位）；payload 中 `pattern` 与输入原串相等（首尾空格不丢）
4. **dirty 逐字段**：enabled / mode / restore / builtins / custom_regexes / 两个词表各自独立计 dirty，顺序稳定且 `salt` 在最后
5. **空盐值不发 / 非空原样发**：`newSalt === ""` 时 payload 无 `salt` 键；非空时 `payload.salt` 与输入（含空格）完全一致
6. **payload 只含协议字段**：无 `id`、无 `salt_configured`；`settingsTabs.test.ts` 钉住 `privacy` 在 `auth` 之后、`backoff` 之前

关键验证场景：

1. **连接生命周期**：首次访问 → `/connect` 重定向 → 输入 URL/API key → `/health` + `/api/providers` 验证 → 进入 Dashboard
2. **响应式布局**：`lg:`（<1280px）→ 2 列图表，`xl:`（≥1280px）→ 3 列图表，`2xl:`（≥1536px）→ 1440px 内容宽度
3. **乐观删除**：删除 Provider → 立即从列表消失 → API 成功 → Routes 刷新；模拟 API 失败 → 列表恢复
4. **日志分页**：首页满 50 条 → Next 按钮可用 → 点击 → offset +50 → 末页不满 50 条 → Next 按钮禁用
5. **401 全局处理**：任何 API 返回 401 → `handle401()` 清除连接状态 → 重定向 `/connect?reason=expired`
6. **固定高度布局**：加载 Logs/Providers 页面，添加足够数据使表格超出视口 → 页面标题和筛选栏保持可见，仅表格内部滚动 → 验证侧边栏导航和底部状态栏始终可交互
7. **固定高度布局边界**：将浏览器窗口调至极小高度（如 600px）→ 图表/表格应有最小可见区域，固定区域不应挤压滚动区至零高度
8. **弹框形态断点**：在 390px / 700px / 900px 三个视口分别打开 New Route、Edit Route、Delete Route 确认、Add/Edit Provider → 前两者应分别为 drawer（bottom）/ drawer / dialog；可用 `document.querySelectorAll('[data-slot=drawer-content]')` 与 `[data-slot=dialog-content]` 计数断言，并同时校验 `window.innerWidth` 与 `matchMedia('(min-width: 768px)')`
9. **语言切换**：Settings → Language 选 English → 导航/表头/toast/表单校验消息即时变英文且 `<html lang>` 变 `en` → 刷新后仍为英文 → 切回中文同理；手动把 `localStorage["sag-ui-lang"]` 改为 `fr` 后刷新 → 界面回退中文且控制台无异常
10. **i18n 门禁**：在任一 `.vue` 里塞入一句中文字面量 → `just ui-i18n-check` 应 exit 1 并打印文件名与行；从 `zh.ts` 删除一个 key → `pnpm typecheck` 应报错
11. **session-sticky 路由**：新建路由选 session-sticky → 两个会话参数输入出现；留空提交 → Network 面板里 payload 不含 `session_ttl_secs` / `session_max_entries`；填 `-1` / `1.5` / 容量 `0` → 就地报错且无请求；编辑既有 session-sticky 路由 → 初值回填，不改则 payload 仍不含两字段（省略 = 保留）；`model_name = "*"` 或 `pipeline = "image"` 提交 → strategy / pipeline 字段就地报错（容量 `0` 仍为顶部错误条显示后端 400 消息）
12. **会话 pin 浮层**：session-sticky 路由的 active target 单元格出现 pin 按钮（其它策略无）；该行无 active target 时单元格只剩该按钮（无 `-`）→ hover 或 Tab 聚焦该按钮出现左侧只读预览（无清除入口，指针在相邻行间扫动时 3 秒内复用快照、不按行发请求；按 A → B → A 的顺序扫过两行后，A 的预览仍显示自己的 pin，不被 B 的响应刷成空）→ 打开浮层 → 预览消失且 Network 面板显示 `GET /api/session-affinity?model=<model>` → 条目含 provider/real_model、key 前 8 位、source、age、expires；活跃 pin 在上、过期残留在下且置灰、TTL 显示「已过期」；`session_ttl_secs = 0` 的路由显示「永不过期」→ 逐条清除 → `DELETE {"key": …}`（body 为全量 32 位）+ toast + 列表项消失 + active target 列重拉；按模型清空 → 首次点击仅将按钮换成确认文案（无请求）→ 确认后 `DELETE {"model": …}`；只让行 B 的 `GET /api/session-affinity?model=B` 失败 → 行 A 的 Tooltip 与浮层仍显示 A 自己的 pin 与条数（不被 B 的错误文案盖住），B 自己的视图则保留上一次列表、错误只在列表下方以非阻塞小字提示 → 让行 B 的请求挂起（延迟响应）→ 行 A 的预览与浮层不转圈、不清空（loading 按 scope）；让行 A 的刷新失败后再次 hover 触发重试 → 重试期间旧错误不消失（不闪 loading / 空态），成功后错误消失 → 关闭浮层后指针原地不动再 hover（或 Tab 移出再移入）→ 预览能重新出现（受控 `:open` 的修复点）；触屏点按钥匙 icon 不出预览、鼠标点击带来的焦点也不弹预览（仅 `:focus-visible`）→ 含过期残留的列表里，过期行在 Tooltip 为 `opacity-70`、在浮层为 `text-muted-foreground opacity-60`
13. **日志会话列**：存在 `session_key` 的行显示前 8 位、`title` 为全量；无会话的行显示 `—`；点击单元格 → 筛选栏内的会话过滤控件原地变成同一全量 key（截断显示、`title` 为全量）且表格立即重查 → 点控件内 X 后控件回到空态输入框（placeholder）且回到无会话筛选的行集
14. **会话信息卡三态**：点一条有注册表记录的 Session 列 → 筛选栏与表格之间出现卡片，会话键前 8 位与全量 `title` 与所点行一致、来源徽标 hover 显示首次 / 最近出现、会话 ID 与首条消息为明文 → 点另一段对话的 Session 列 → 新响应返回前卡片已回到降级形态（不会把上一段对话的首条消息显示在新哈希下）→ 粘贴一个无记录的 key 回车 → 卡片仍显示该 key，但只剩会话键 + 降级文案 → 点 X 清除会话过滤 → 卡片整张消失（`v-if`）
15. **实时在途徽章**：打开路由页 → 首帧到达前徽章行不渲染，到达后显示 `◉ 处理中 N`（无流量时为「空闲 — 无正在处理的请求」）；发一个流式请求 → 对应 route 徽章出现（绿点脉冲、`×1`），结束后徽章消失并回到空闲；断开 gateway（或断网）→ 徽章置灰 + 「连接断开，重连中…」且计数**不归零**，恢复后自动回实时态；把 API key 改错后重连 → 跳转 `/connect` 而不是无限「重连中」
16. **隐私设置**：Settings → 隐私（`?tab=privacy`，侧边栏同步出现且无新增顶级导航）→ 初次加载后两张摘要卡一致、无未保存提示 → 关总开关、切 `warn`、关一个检测器 → 摘要卡即时变「有未保存的更改」但 Network 无请求 → 保存 → 仅一次 `PUT /api/config`，body 含完整 `privacy` 对象、不含 `salt` / `salt_configured` → 成功后表单以响应快照重建、草稿回到同步；改一项后撤销 → 回到确认配置；保存中按钮为「保存中…」且全部控件与撤销不可点 → 让保存返回 400 → toast 为「保存未确认：<后端原文>」，草稿与新盐值保留；让 `GET /api/config` 失败或返回无 `privacy` 的旧快照 → 只出错误 / 不可用提示与重试，**不**渲染一份关闭状态的表单

17. **新建供应商表单的校验与保存锁定**（需本地 Vite + 假网关，见变更文件）：超时字段：基础 tab 填 `-1`（原生校验不拦）→ 切到基础 tab、聚焦 `#timeout_secs`、横幅「超时时间必须是正整数（秒）」、无请求；section 的 `timeout_secs` 填 `1e`（半截输入，`type=text` 保真）后**折叠**高级块 → 切到 APIs、自动展开该块、聚焦 `#timeout-<uid>`、零请求且原值 `1e` 保留；填写合法指数 `1e3` 则一次 `POST` 里是 `1000`；编辑表单填 `1e3` 后切走 APIs 再保存 → `PUT` 里仍是 `1000`；非提交动作：在有效草稿上分别点模型测试 / 创建路由 / 删除模型 / 删除 KV 行 → 各自只做自己的事（`POST /api/model/test`、叠一层「创建路由」弹框、行消失）且 `POST /api/providers` 计数为 0、新建弹框与草稿保持；普通失败（400）保留草稿，401 走既有 `handle401()` 跳 `/connect?reason=expired` 并丢弃草稿。填名称 + key 但不打开 APIs 就提交 → 无请求、切到 APIs、横幅提示且焦点在 `#api-kind-select`；section 的 Base URL 留空、停在模型 tab 提交 → 无请求、切到 APIs、焦点该 Base URL；非法 `model_overrides` JSON 在模型 tab 提交 → 切到 APIs、高级块自动展开、原始文本逐字保留；名称为空在模型 tab 提交 → 切到基础 tab、聚焦并标注 `#name`；key 行删除 → 不发请求；慢速保存期间 Escape / 遮罩点击（桌面与 375px 抽屉）→ 弹框与草稿保持、Cancel 与提交禁用、关闭图标消失；失败返回后横幅 + 草稿在、控件恢复；连发多次 `requestSubmit()` → 仅一个 POST；`type=number` 填 `1.5` 后停在别的 tab 提交 → 切到该控件所在 tab 并在第一个非法控件上播报原生消息；375px / 320px 基础 tab 面板 `scrollWidth == clientWidth`

18. **供应商表单的草稿锁与快捷路由名称锁**（需本地 Vite + 假网关，`post_mode` / `put_mode` / `route_mode` 与 `delay_secs` 旋钮，见变更文件）：把写请求调成延迟（成功与失败各一遍，桌面与 375px 抽屉各一遍）→ 请求在途时四个 `role=tabpanel` 均 `inert`、容器 `aria-busy="true"`、tab 条仍可切（点其它 tab 后该面板 `data-state=active`）；点名称 / `base_url` 输入后 `document.activeElement` 落在面板外、真实按键不改变输入值；用 `element.click()` 直接点「移除 API section」与「回填 N 个协议」→ section 数与 `base_url` 均不变（闸在事件处理层）；失败落地后 `inert` / `aria-busy` 全部恢复，名称 / 超时 / key / `base_url` / header / strip_fields / 草稿模型逐项保留且可继续编辑，写请求恰 1 次；「保存并继续」在途时提示条消失、模型 tab 的 combobox 不展开、徽标移除被丢弃；`QuickRouteDialog`（`ModelManager` 与 `ProviderList` 两个宿主各一遍）确认后在途时 `#quick-route-name` 为 `disabled`、真实按键不改值，路由失败后弹框与预填名称保留、输入恢复可编辑，重试只重发该名称。**校验失败的焦点**（零写请求）：基础超时 `1e` → `document.activeElement.id === "timeout_secs"`、基础 tab active；清空 key → 焦点为第一个 key 输入；`base_url` 留空 → `activeElement.id === "base-url-<uid>"`；高级 `body_overrides` 非法 JSON → 焦点落在 key 为 `max_tokens` 的输入；名称为空 → `activeElement.id === "name"` 且 `aria-invalid="true"`（读真实 `document.activeElement`，不读助手返回值）。**同 tick 名称输入**：在同一个 JS 任务里点「确认」后立即 `input.value='renamed-by-ime'` + `dispatchEvent(input)` → `input.value` 回到草稿名、下一次渲染后 `disabled=true`、`POST /api/routes` 的 `model_name` 即草稿名；失败后继续键入得到草稿名 + 新字符（被丢弃的文本不复活），重试 payload 就是该可见名

## 变更记录

- [0019 供应商表单保存期间锁定全部草稿入口与快捷路由名称锁](changes/0019-provider-draft-lock-and-quick-route-name.md)

- [0018 模型快捷建路由：未保存 Provider 的「保存并继续」与保存后继续确认](changes/0018-model-quick-route-save-and-continue.md)

- [0017 新建供应商弹框：全 tab 校验、错误定位与保存中的关闭守卫](changes/0017-provider-add-form-validation-and-dismissal.md)
- [0016 Route 表单支持 `systemone` pipeline](changes/0016-route-systemone-pipeline.md)
- [0015 systemone API 类型的前端支持](changes/0015-systemone-api-kind.md)
- [0014 设置页隐私过滤配置](changes/0014-privacy-settings.md)
- [0013 路由页实时在途请求徽章行（SSE）](changes/0013-routes-live-inflight-badges.md)
- [0012 会话 pin 图标 hover 预览与活跃 pin 置顶/置灰](changes/0012-session-pin-tooltip-and-active-pin-ordering.md)
- [0011 日志页会话信息卡](changes/0011-logs-session-info-card.md)
- [0010 日志页会话键过滤项内联显示](changes/0010-logs-session-filter-inline-control.md)
- [0009 UI 对接 session-affinity 观测与会话列/校验提示](changes/0009-session-affinity-pins-and-log-session-column.md)
- [0008 UI 补齐 `session_sticky` 路由策略](changes/0008-session-sticky-route-strategy.md)
- [0007 Provider 列表删除 Status 列](changes/0007-provider-list-drop-status-column.md)
- [0006 路由 Target 改为浮窗搜索多选](changes/0006-target-picker-dialog.md)
- [0005 构建侧收尾：`vendor-chart` 分包与删除 favicon 死引用](changes/0005-build-chunk-splitting-and-favicon.md)
- [0004 UI 多语言支持（i18n，第一版 en/zh）](changes/0004-ui-i18n-language-switching.md)
- [0003 移动端弹框统一为底部抽屉](changes/0003-responsive-modal-drawer.md)
- [0002 表格固定表头与玻璃拟态效果](changes/0002-sticky-header.md)
- [0001 初始化与大屏幕响应式优化](changes/0001-initial.md)
