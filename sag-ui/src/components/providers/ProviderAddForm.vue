<script setup lang="ts">
import { Info, Loader2 } from "@lucide/vue"
import { useForm } from "@tanstack/vue-form"
import { useMediaQuery } from "@vueuse/core"
import { computed, nextTick, ref } from "vue"
import { toast } from "vue-sonner"
import { z } from "zod"
import ApisEditor from "@/components/providers/ApisEditor.vue"
import ProviderAdvancedTab from "@/components/providers/ProviderAdvancedTab.vue"
import ProviderBasicFields from "@/components/providers/ProviderBasicFields.vue"
import ProviderModelsTab from "@/components/providers/ProviderModelsTab.vue"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Drawer,
  DrawerClose,
  DrawerContent,
  DrawerDescription,
  DrawerFooter,
  DrawerHeader,
  DrawerTitle,
} from "@/components/ui/drawer"
import { Field, FieldError, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useProviderProbe } from "@/composables/useProviderProbe"
import { toChatIrFallback } from "@/lib/apis-catalog"
import { t } from "@/lib/i18n"
import { isValidTimeoutSecs, timeoutSecsValue } from "@/lib/provider-timeout"
import { routeNeedsProviderSave } from "@/lib/quickRoute"
import type { QuickRouteTarget } from "@/lib/quickRoute"
import { getErrorMessage } from "@/lib/utils"
import { useProviderStore } from "@/stores/providers"
import type { ApiConfig, ApiKind, ProxyMode } from "@/types/api"

// Self-framing modal: Dialog on desktop, Drawer on mobile — mirrors the
// container mechanics of ProviderEditForm so both provider forms own theirs.
const isDesktop = useMediaQuery("(min-width: 640px)")

const Modal = computed(() => ({
  Root: isDesktop.value ? Dialog : Drawer,
  Content: isDesktop.value ? DialogContent : DrawerContent,
  Header: isDesktop.value ? DialogHeader : DrawerHeader,
  Title: isDesktop.value ? DialogTitle : DrawerTitle,
  Description: isDesktop.value ? DialogDescription : DrawerDescription,
  Footer: isDesktop.value ? DialogFooter : DrawerFooter,
  Close: isDesktop.value ? DialogClose : DrawerClose,
}))

const store = useProviderStore()

defineProps<{
  open?: boolean
}>()

const emit = defineEmits<{
  close: []
  created: []
  /** Provider saved *and* the quick-route continuation was confirmed. */
  continueRoute: [target: QuickRouteTarget]
}>()

const adding = ref(false)
/**
 * `true` only while the `POST /api/providers` is actually awaited.
 *
 * `adding` spans the whole submit attempt (buttons, dismissal, double-submit),
 * but the draft lock must not cover the validation phase: a validation failure
 * focuses the offending control (`revealAndFocus`), and an `inert` panel refuses
 * focus — the error would then land nowhere.
 */
const inFlight = ref(false)
const apiError = ref("")

// ── Quick-route continuation intent ─────────────────────────────────
// Set only by "save and continue", owned by exactly one submit attempt and
// consumed on success; validation/API failures clear it so a later plain save
// never continues a stale route intent.
const routeIntent = ref<string | null>(null)

function takeRouteIntent(): string | null {
  const model = routeIntent.value
  routeIntent.value = null
  return model
}

// ── Tabs ─────────────────────────────────────────────────────
// The active tab is controlled so a validation failure can route the user to
// the tab that owns the offending field. Every panel stays mounted
// (`unmount-on-hide=false` + `force-mount`, see the template) for two reasons:
//   1. `ApisEditor.validate()` lives on a component instance — an unmounted
//      editor silently skipped its checks (a blank `base_url` could be posted
//      from another tab) and lost the raw drafts on every tab switch.
//   2. Those drafts are the only lossless copy of invalid input: a malformed
//      `model_overrides` JSON is dropped when the catalog is deserialized.
type TabValue = "basic" | "apis" | "models" | "advanced"

const activeTab = ref<TabValue>("basic")
const tabsHost = ref<HTMLElement | null>(null)
const errorBanner = ref<HTMLElement | null>(null)
const basicFields = ref<{ focusFirstApiKey: () => boolean } | null>(null)

function panelEl(tab: TabValue): HTMLElement | null {
  return tabsHost.value?.querySelector<HTMLElement>(`[data-tab-panel="${tab}"]`) ?? null
}

async function revealTab(tab: TabValue) {
  activeTab.value = tab
  await nextTick()
}

/**
 * Route a validation failure to the tab that owns the field and focus it; when
 * the field cannot be found the always-visible error banner takes the focus so
 * the message is never silent.
 */
async function revealAndFocus(tab: TabValue, focus: () => boolean | Promise<boolean>) {
  await revealTab(tab)
  await focus()
  // The helpers report "element exists", which is not proof: hidden panels and
  // `inert` subtrees refuse focus. Verify the real `document.activeElement` and
  // fall back to the banner, so a refused focus never swallows the message.
  const panel = panelEl(tab)
  const active = document.activeElement
  if (!active || active === document.body || active === panel || !panel?.contains(active)) {
    errorBanner.value?.focus()
  }
}

function focusName(): boolean {
  const input = panelEl("basic")?.querySelector<HTMLInputElement>("#name") ?? null
  input?.focus()
  return !!input
}

function focusTimeout(): boolean {
  const input = panelEl("basic")?.querySelector<HTMLInputElement>("#timeout_secs") ?? null
  input?.focus()
  return !!input
}

/** Focus the advanced KV row for `key` (the raw JSON that failed to parse). */
function focusKvRow(key: string): boolean {
  const inputs = panelEl("advanced")?.querySelectorAll<HTMLInputElement>("input") ?? []
  for (const input of inputs) {
    if (input.value === key) {
      input.focus()
      return true
    }
  }
  return false
}

function onOpenChange(v: boolean) {
  // A pending save owns the dialog: a delayed error must not land on an
  // unmounted form (Escape / overlay / close button all funnel through here).
  if (!v && adding.value) return
  if (!v) emit("close")
}

// Vaul gates drag / overlay / Escape behind `dismissible`; the desktop Dialog
// needs its own outside/Escape guards (bound on the content below).
const modalRootProps = computed(() => (isDesktop.value ? {} : { dismissible: !adding.value }))

function preventDismissWhileAdding(event: Event) {
  if (adding.value) event.preventDefault()
}

// ── API keys management ──────────────────────────────────────
const apiKeys = ref<string[]>([""])
const keyStrategy = ref<"fill_first" | "round_robin">("fill_first")

// ── Model management ─────────────────────────────────────────
const enabledModels = ref<string[]>([])

function parsedHeadersValue(): Record<string, string> {
  return headers.value.reduce(
    (acc, h) => {
      if (h.key.trim() && h.value.trim()) acc[h.key.trim()] = h.value.trim()
      return acc
    },
    {} as Record<string, string>,
  )
}

function roleMappingsMap(): Record<string, string> {
  return roleMappingsList.value.reduce(
    (acc, m) => {
      if (m.key.trim() && m.value.trim()) acc[m.key.trim()] = m.value.trim()
      return acc
    },
    {} as Record<string, string>,
  )
}

// ── Proxy mode ───────────────────────────────────────────────
// Inherit (default) follows the gateway-level proxy_url; never reuse a
// saved value — the form's current selection is always what gets sent.
const proxyMode = ref<ProxyMode>("inherit")

// ── KV pairs ─────────────────────────────────────────────────
const headers = ref<{ key: string; value: string }[]>([])
const roleMappingsList = ref<{ key: string; value: string }[]>([])
const bodyOverrides = ref<{ key: string; value: string }[]>([])
const stripFields = ref<string[]>([])

// ── Protocol probe (shared composable) ───────────────────────
const {
  apis,
  fallback,
  apisEditor,
  protocolSections,
  probeKind,
  probeApi,
  onFetchModels,
  onTestModel,
} = useProviderProbe({
  apiKeys,
  proxyMode,
  getHeaders: parsedHeadersValue,
})

// ── Form ─────────────────────────────────────────────────────
const form = useForm({
  defaultValues: {
    name: "",
    // Raw input text (not `Number()`): a `type=number` field reports `""` for
    // in-progress text such as `1e`, which would look like "unset" and could be
    // submitted as omitted. The raw string keeps every keystroke lossless and
    // `provider-timeout.ts` decides what is actually valid.
    timeout_secs: "",
  },
  // `validators` is a getter (not a plain schema) so the messages re-resolve
  // through `t()` on every validation: form-core re-reads `options.validators`
  // on each run, so the schema is rebuilt after a locale switch.
  get validators() {
    return {
      onSubmit: z.object({
        name: z.string().min(1, t("providers.form.nameRequired")),
        timeout_secs: z.string(),
      }),
    }
  },
  // `name` is the only TanStack-validated field: when it fails the form never
  // reaches `onSubmit`, so the reveal has to happen from this hook.
  onSubmitInvalid: () => {
    routeIntent.value = null
    return revealAndFocus("basic", focusName)
  },
  onSubmit: async ({ value }) => {
    const routeModel = takeRouteIntent()
    apiError.value = ""

    // Immutable snapshot of this attempt's payload. The model list stays
    // interactive until `adding` lands (and the parent may refetch lists after
    // the request), so eligibility is judged on exactly the bytes sent — never
    // on a draft read back after the await.
    const savedName = value.name
    const savedModels = [...enabledModels.value]

    // `timeout_secs` 是可选字段（留空 = 继承默认值），填了就必须满足后端契约：
    // `u64` 且 > 0（`sag-config` 的 "must be greater than 0"）。判据与每个 API
    // section 的三个超时字段共用 `provider-timeout.ts`，不依赖输入框是否可见。
    if (!isValidTimeoutSecs(value.timeout_secs)) {
      apiError.value = t("providers.form.timeoutPositiveInteger")
      await revealAndFocus("basic", focusTimeout)
      return
    }

    const validKeys = apiKeys.value.filter((k) => k.trim().length > 0)
    if (validKeys.length === 0) {
      apiError.value = t("providers.form.apiKeyRequired")
      await revealAndFocus("basic", () => basicFields.value?.focusFirstApiKey() ?? false)
      return
    }

    // The editor owns the whole `apis` catalog and its raw drafts, so its
    // validation has to run on every submit, whichever tab is visible.
    const editor = apisEditor.value
    if (!editor) {
      // Defensive: the editor is mounted for the dialog's whole lifetime. Never
      // fall through and post an unvalidated catalog.
      apiError.value = t("providers.apis.validate.atLeastOneSection")
      await revealAndFocus("apis", () => false)
      return
    }
    const apisError = editor.validate()
    if (apisError) {
      apiError.value = apisError
      await revealAndFocus("apis", () => editor.focusFirstInvalid())
      return
    }

    const parsedHeaders = parsedHeadersValue()
    const parsedRoleMappings = roleMappingsMap()

    const parsedOverrides: Record<string, any> = {}
    let invalidOverride: string | null = null
    for (const { key, value: val } of bodyOverrides.value) {
      if (!key.trim()) continue
      try {
        parsedOverrides[key.trim()] = val.trim() ? JSON.parse(val) : val
      } catch {
        invalidOverride = key.trim()
        break
      }
    }
    if (invalidOverride !== null) {
      apiError.value = t("providers.form.bodyOverrideInvalidJson", { key: invalidOverride })
      await revealAndFocus("advanced", () => focusKvRow(invalidOverride))
      return
    }

    const filteredStrip = stripFields.value.filter((f) => f.trim().length > 0)
    const fallbackKind = toChatIrFallback(fallback.value)

    // Only the request itself locks the draft (`inFlight`); `adding` above keeps
    // the attempt exclusive but leaves the panels focusable, so the validation
    // failures in this function can still reveal their field.
    inFlight.value = true
    try {
      await store.addProvider({
        name: savedName,
        api_keys: validKeys,
        key_strategy: keyStrategy.value,
        apis: apis.value as Record<ApiKind, ApiConfig>,
        ...(fallbackKind ? { fallback: fallbackKind } : {}),
        enabled_models: savedModels,
        headers: Object.keys(parsedHeaders).length > 0 ? parsedHeaders : undefined,
        role_mappings: Object.keys(parsedRoleMappings).length > 0 ? parsedRoleMappings : undefined,
        body_overrides: Object.keys(parsedOverrides).length > 0 ? parsedOverrides : undefined,
        strip_fields: filteredStrip.length > 0 ? filteredStrip : undefined,
        timeout_secs: timeoutSecsValue(value.timeout_secs),
        proxy_mode: proxyMode.value,
      })

      // Continue only for the just-persisted target. The saved name (not the
      // draft) and the model list actually sent decide eligibility, and the
      // model must still be in that sent list: an empty list is "unrestricted"
      // for the backend, not permission to route a target the user removed.
      if (
        routeModel &&
        savedModels.includes(routeModel) &&
        !routeNeedsProviderSave({ name: savedName, enabledModels: savedModels }, routeModel)
      ) {
        emit("continueRoute", { provider: savedName, model: routeModel })
        return
      }

      emit("created")
    } catch (e: any) {
      apiError.value = getErrorMessage(e)
      throw e
    } finally {
      inFlight.value = false
    }
  },
})

function isInvalid(field: any): boolean {
  return field.state.meta.isTouched && field.state.meta.errors.length > 0
}

async function submitForm() {
  // Guard duplicate submits (Enter twice, click + Enter): one POST per attempt.
  if (adding.value) return
  apiError.value = ""
  adding.value = true
  try {
    await form.handleSubmit()
  } catch (e: any) {
    if (!apiError.value) toast.error(getErrorMessage(e))
  } finally {
    adding.value = false
    // A submit attempt never leaves its intent behind, whatever happened.
    routeIntent.value = null
  }
}

async function handleSubmit(event: Event) {
  event.preventDefault()
  await submitForm()
}

/** Explicit "save and continue": one submit attempt carrying the route intent. */
function onSaveAndContinue(model: string) {
  // Stale-model guard: the prompt's target must still be a selected model.
  if (adding.value || !enabledModels.value.includes(model)) return
  routeIntent.value = model
  void submitForm()
}

/**
 * Parent-side lock for the model list while a save is pending. The child's
 * `disabled` prop only lands on the next render, so a badge/option activation
 * in the same tick as the save start would still reach this boundary; the
 * authoritative `adding` flag drops it (payload snapshots stay untouched).
 */
function onEnabledModelsUpdate(next: string[]) {
  if (adding.value) return
  enabledModels.value = next
}
</script>

<template>
  <component
    :is="Modal.Root"
    :open="open ?? true"
    v-bind="modalRootProps"
    @update:open="onOpenChange"
  >
    <component
      :is="Modal.Content"
      class="flex max-h-[85vh] flex-col overflow-hidden sm:max-w-2xl"
      :show-close-button="isDesktop ? !adding : undefined"
      @escape-key-down="preventDismissWhileAdding"
      @pointer-down-outside="preventDismissWhileAdding"
      @interact-outside="preventDismissWhileAdding"
    >
      <component :is="Modal.Header" class="shrink-0">
        <component :is="Modal.Title" class="flex items-center gap-1.5">
          {{ $t("providers.addForm.title") }}
          <Tooltip>
            <TooltipTrigger as-child>
              <Info class="text-muted-foreground h-3.5 w-3.5 cursor-help" />
            </TooltipTrigger>
            <TooltipContent side="top" class="max-w-xs font-normal break-words whitespace-normal">
              {{ $t("providers.addForm.description") }}
            </TooltipContent>
          </Tooltip>
        </component>
        <!-- Visually hidden, keeps the dialog description for assistive tech. -->
        <component :is="Modal.Description" class="sr-only">
          {{ $t("providers.addForm.description") }}
        </component>
      </component>

      <div
        v-if="apiError"
        ref="errorBanner"
        role="alert"
        tabindex="-1"
        class="mx-6 mb-2 shrink-0 rounded-md bg-red-50 px-3 py-2 text-sm text-red-500 outline-none"
      >
        {{ apiError }}
      </div>

      <div
        ref="tabsHost"
        class="min-h-0 min-w-0 flex-1 overflow-y-auto px-2 pb-4 sm:px-6"
        :aria-busy="inFlight"
      >
        <!-- Every constraint inside this form is validated in JS
             (`provider-timeout.ts` + `ApisEditor`), so there is no `@invalid`
             listener: the timeout fields are deliberately text inputs (a
             `type=number` field would report `""` for in-progress text like
             `1e`, losing the raw draft and any native `invalid` state). -->
        <form id="provider-add-form" @submit.prevent="handleSubmit">
          <!-- While the POST is in flight (`inFlight`) the payload is already
               snapshotted, so every draft entry is locked: `inert` covers each
               panel subtree as a whole (native inputs, nested key / KV editors,
               reka triggers), while the tab strip above stays usable. The lock
               starts after validation, so a rejected submit can still focus its
               field; async writes that outlive the lock (probe backfill) are
               dropped at their own boundary. -->
          <Tabs v-model="activeTab" :unmount-on-hide="false">
            <TabsList class="mb-4">
              <TabsTrigger value="basic">{{ $t("providers.tabs.basic") }}</TabsTrigger>
              <TabsTrigger value="apis">{{ $t("providers.tabs.apis") }}</TabsTrigger>
              <TabsTrigger value="models">{{ $t("providers.tabs.models") }}</TabsTrigger>
              <TabsTrigger value="advanced">{{ $t("providers.tabs.advanced") }}</TabsTrigger>
            </TabsList>

            <!-- ─── Tab: Basic ──────────────────────────────────── -->
            <TabsContent
              value="basic"
              force-mount
              class="data-[state=inactive]:hidden"
              :inert="inFlight || undefined"
            >
              <div data-tab-panel="basic" class="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <form.Field name="name" #default="{ field }">
                  <Field :data-invalid="isInvalid(field)">
                    <div class="flex items-center justify-between gap-4">
                      <FieldLabel :for="field.name" class="shrink-0">{{
                        $t("providers.form.nameLabel")
                      }}</FieldLabel>
                      <Input
                        :id="field.name"
                        :model-value="field.state.value"
                        :placeholder="$t('providers.form.namePlaceholder')"
                        class="w-full max-w-56 min-w-0"
                        :aria-invalid="isInvalid(field)"
                        @blur="field.handleBlur"
                        @input="field.handleChange(($event.target as HTMLInputElement).value)"
                      />
                    </div>
                    <FieldError v-if="isInvalid(field)" :errors="field.state.meta.errors" />
                  </Field>
                </form.Field>

                <form.Field name="timeout_secs" #default="{ field }">
                  <Field :data-invalid="isInvalid(field)">
                    <div class="flex items-center justify-between gap-4">
                      <FieldLabel :for="field.name" class="shrink-0">{{
                        $t("providers.form.timeoutLabel")
                      }}</FieldLabel>
                      <Input
                        :id="field.name"
                        type="text"
                        inputmode="numeric"
                        :model-value="field.state.value"
                        :placeholder="$t('providers.addForm.timeoutPlaceholder')"
                        class="w-24"
                        :aria-invalid="isInvalid(field)"
                        @blur="field.handleBlur"
                        @input="field.handleChange(($event.target as HTMLInputElement).value)"
                      />
                    </div>
                    <FieldError v-if="isInvalid(field)" :errors="field.state.meta.errors" />
                  </Field>
                </form.Field>

                <ProviderBasicFields
                  ref="basicFields"
                  v-model:api-keys="apiKeys"
                  v-model:key-strategy="keyStrategy"
                  v-model:proxy-mode="proxyMode"
                />
              </div>
            </TabsContent>

            <!-- ─── Tab: APIs ───────────────────────────────────── -->
            <TabsContent
              value="apis"
              force-mount
              class="data-[state=inactive]:hidden"
              :inert="inFlight || undefined"
            >
              <div data-tab-panel="apis" class="min-w-0 space-y-4">
                <ApisEditor
                  ref="apisEditor"
                  v-model="apis"
                  v-model:fallback="fallback"
                  :api-keys="apiKeys"
                  :proxy-mode="proxyMode"
                  :provider-headers="parsedHeadersValue()"
                  :locked="inFlight"
                  raw-timeout-inputs
                />
              </div>
            </TabsContent>

            <!-- ─── Tab: Models ─────────────────────────────────── -->
            <TabsContent
              value="models"
              force-mount
              class="data-[state=inactive]:hidden"
              :inert="inFlight || undefined"
            >
              <div data-tab-panel="models" class="space-y-3">
                <ProviderModelsTab
                  :provider-name="form.state.values.name"
                  :protocol-sections="protocolSections"
                  :probe-api="probeApi"
                  :disabled="adding"
                  v-model:probe-kind="probeKind"
                  :enabled-models="enabledModels"
                  @update:enabled-models="onEnabledModelsUpdate"
                  @fetch-models="onFetchModels"
                  @test-model="onTestModel"
                  @save-and-continue="onSaveAndContinue"
                />
              </div>
            </TabsContent>

            <!-- ─── Tab: Advanced ───────────────────────────────── -->
            <TabsContent
              value="advanced"
              force-mount
              class="data-[state=inactive]:hidden"
              :inert="inFlight || undefined"
            >
              <div data-tab-panel="advanced" class="space-y-4">
                <ProviderAdvancedTab
                  v-model:headers="headers"
                  v-model:body-overrides="bodyOverrides"
                  v-model:strip-fields="stripFields"
                  v-model:role-mappings="roleMappingsList"
                />
              </div>
            </TabsContent>
          </Tabs>
        </form>
      </div>

      <component :is="Modal.Footer" class="shrink-0">
        <component :is="Modal.Close" as-child>
          <Button variant="outline" size="sm" type="button" :disabled="adding">
            {{ $t("common.cancel") }}
          </Button>
        </component>
        <Button type="submit" form="provider-add-form" size="sm" :disabled="adding">
          <Loader2 v-if="adding" class="h-3.5 w-3.5 animate-spin" />
          {{ adding ? $t("providers.addForm.adding") : $t("providers.addForm.createProvider") }}
        </Button>
      </component>
    </component>
  </component>
</template>
