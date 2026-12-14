<script setup lang="ts">
import { Info, Loader2 } from "@lucide/vue"
import { computed, ref } from "vue"
import { toast } from "vue-sonner"
import ApisEditor from "@/components/providers/ApisEditor.vue"
import ProviderAdvancedTab from "@/components/providers/ProviderAdvancedTab.vue"
import ProviderBasicFields from "@/components/providers/ProviderBasicFields.vue"
import ProviderModelsTab from "@/components/providers/ProviderModelsTab.vue"
import { Button } from "@/components/ui/button"
import { FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useProviderProbe } from "@/composables/useProviderProbe"
import { useResponsiveModal } from "@/composables/useResponsiveModal"
import { toChatIrFallback } from "@/lib/apis-catalog"
import { t } from "@/lib/i18n"
import { timeoutSecsValue } from "@/lib/provider-timeout"
import { routeNeedsProviderSave } from "@/lib/quickRoute"
import type { QuickRouteTarget } from "@/lib/quickRoute"
import { getErrorMessage } from "@/lib/utils"
import { useProviderStore } from "@/stores/providers"
import type { Provider, ProxyMode } from "@/types/api"

const { isDesktop, Modal } = useResponsiveModal()

const store = useProviderStore()

const props = defineProps<{
  provider: Provider
}>()

const emit = defineEmits<{
  close: []
  updated: []
  /** Provider saved *and* the quick-route continuation was confirmed. */
  continueRoute: [target: QuickRouteTarget]
}>()

const open = ref(true)
const saving = ref(false)
/**
 * `true` only while the `PUT /api/providers` is actually awaited.
 *
 * `saving` spans the whole save attempt (buttons, dismissal, double-submit),
 * while the draft lock is tied to the request: keeping them apart means a
 * rejected save never holds the panels `inert` (an `inert` subtree refuses
 * focus, so a validation error could not be revealed).
 */
const inFlight = ref(false)
const apiError = ref("")

// ── Quick-route continuation intent ─────────────────────────────────
// Set only by "save and continue", owned by exactly one save attempt and
// consumed on success; validation/API failures clear it so a later plain save
// never continues a stale route intent.
const routeIntent = ref<string | null>(null)

function takeRouteIntent(): string | null {
  const model = routeIntent.value
  routeIntent.value = null
  return model
}

function onOpenChange(v: boolean) {
  // A pending PUT owns the dialog: a delayed error must not land on an
  // unmounted form (Escape / overlay / close button / drawer drag all funnel
  // through here). The `finally` in `handleSubmit` restores dismissal.
  if (!v && saving.value) return
  if (!v) emit("close")
}

function preventDismissWhileSaving(event: Event) {
  if (saving.value) event.preventDefault()
}

// Vaul gates drag / overlay / Escape behind `dismissible`; the desktop Dialog
// needs its own guards (bound on the content below).
const modalRootProps = computed(() => (isDesktop.value ? {} : { dismissible: !saving.value }))

// ── Basic fields ─────────────────────────────────────────────
// Raw input text (not `Number()`): a `type=number` field reports `""` for
// in-progress text such as `1e`, which would look like "unset" and could be
// submitted as an omitted/zero value. `provider-timeout.ts` owns the verdict,
// same as the add form and the per-API fields.
const timeoutSecs = ref(String(props.provider.timeout_secs))

// ── Proxy mode ───────────────────────────────────────────────
// Initialize from the saved provider; the current in-memory selection is
// always what gets sent (explicitly, so switching back to inherit works).
const proxyMode = ref<ProxyMode>(props.provider.proxy_mode ?? "inherit")

// ── API keys ─────────────────────────────────────────────────
const apiKeys = ref<string[]>([...props.provider.api_keys])
const keyStrategy = ref<"fill_first" | "round_robin">(props.provider.key_strategy)

// ── Models ───────────────────────────────────────────────────
const enabledModels = ref<string[]>([...props.provider.enabled_models])

// ── KV pairs ─────────────────────────────────────────────────
const headersList = ref<{ key: string; value: string }[]>(
  Object.entries(props.provider.headers ?? {}).map(([k, v]) => ({ key: k, value: v })),
)
const bodyOverridesList = ref<{ key: string; value: string }[]>(
  Object.entries(props.provider.body_overrides ?? {}).map(([k, v]) => ({
    key: k,
    value: typeof v === "string" ? v : JSON.stringify(v),
  })),
)
const stripFieldsList = ref<string[]>([...(props.provider.strip_fields ?? [])])
const roleMappingsList = ref<{ key: string; value: string }[]>(
  Object.entries(props.provider.role_mappings ?? {}).map(([k, v]) => ({ key: k, value: v })),
)

function headersMap(): Record<string, string> {
  const m: Record<string, string> = {}
  for (const { key, value } of headersList.value) {
    if (key.trim() && value.trim()) m[key.trim()] = value.trim()
  }
  return m
}

function roleMappingsMap(): Record<string, string> {
  const m: Record<string, string> = {}
  for (const { key, value } of roleMappingsList.value) {
    if (key.trim() && value.trim()) m[key.trim()] = value.trim()
  }
  return m
}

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
  initialApis: props.provider.apis,
  initialFallback: props.provider.fallback ?? null,
  apiKeys,
  proxyMode,
  getHeaders: headersMap,
})

// ── Submit ───────────────────────────────────────────────────
async function handleSubmit() {
  // One PUT per attempt, even if the footer button and the contextual action
  // are triggered in the same tick.
  if (saving.value) return
  const routeModel = takeRouteIntent()
  apiError.value = ""
  saving.value = true
  try {
    // Basic timeout is a required persisted value: raw text is parsed with the
    // shared contract (empty / `1e` / `1.5` / `0` invalid, `1e3` = 1000), so a
    // malformed edit can never turn into an omitted or zero PUT value.
    const parsedTimeout = timeoutSecsValue(timeoutSecs.value)
    if (parsedTimeout === undefined) {
      apiError.value = t("providers.form.timeoutPositiveInteger")
      return
    }

    // Immutable snapshot of this attempt's model list: the post-save jump must
    // be judged on exactly the list that was sent (an unchanged list uses a
    // copy of the persisted/effective models).
    const savedName = props.provider.name
    const savedModels = [...enabledModels.value]

    const validKeys = apiKeys.value.filter((k) => k.trim())
    const payload: Record<string, any> = {}

    const apisError = apisEditor.value?.validate()
    if (apisError) {
      apiError.value = apisError
      return
    }

    if (validKeys.length > 0) {
      payload.api_keys = validKeys
    }
    payload.key_strategy = keyStrategy.value

    // Whole-directory replace: send the full catalog on every save.
    payload.apis = apis.value
    // Triple-state fallback patch: a value sets, `null` clears (back to the
    // single-protocol auto default) — both states are always explicit here.
    // The value is narrowed to a chat-IR protocol: `image` / `systemone` are not
    // valid fallbacks, so they are sent as `null` (cleared).
    payload.fallback = toChatIrFallback(fallback.value)

    if (parsedTimeout !== props.provider.timeout_secs) {
      payload.timeout_secs = parsedTimeout
    }

    const parsedHeaders = headersMap()
    if (JSON.stringify(parsedHeaders) !== JSON.stringify(props.provider.headers ?? {})) {
      payload.headers = parsedHeaders
    }

    const parsedRoleMappings = roleMappingsMap()
    if (JSON.stringify(parsedRoleMappings) !== JSON.stringify(props.provider.role_mappings ?? {})) {
      payload.role_mappings = parsedRoleMappings
    }

    const parsedBodyOverrides: Record<string, any> = {}
    for (const { key, value: val } of bodyOverridesList.value) {
      if (!key.trim()) continue
      try {
        parsedBodyOverrides[key.trim()] = val.trim() ? JSON.parse(val) : val
      } catch {
        apiError.value = t("providers.form.bodyOverrideInvalidJson", { key })
        return
      }
    }
    if (
      JSON.stringify(parsedBodyOverrides) !== JSON.stringify(props.provider.body_overrides ?? {})
    ) {
      payload.body_overrides = parsedBodyOverrides
    }

    const parsedStripFields = stripFieldsList.value.filter((s) => s.trim()).map((s) => s.trim())
    if (JSON.stringify(parsedStripFields) !== JSON.stringify(props.provider.strip_fields ?? [])) {
      payload.strip_fields = parsedStripFields
    }

    if (JSON.stringify(savedModels) !== JSON.stringify(props.provider.enabled_models ?? [])) {
      payload.enabled_models = savedModels
    }

    // Always send the current proxy mode — an explicit "inherit" is required
    // to reset a provider that was saved as enabled/disabled.
    payload.proxy_mode = proxyMode.value

    // Only the request itself locks the draft (see `inFlight`).
    inFlight.value = true
    await store.updateProvider(props.provider.name, payload)
    toast.success(t("providers.toast.updated", { name: props.provider.name }))

    // The saved snapshot is the oracle: an unrestricted (empty) list or one
    // that contains the model can route right away; anything else falls back
    // to the plain close (no route, no second save). The model must still be
    // in the sent list — an empty list is not permission to route a removed
    // candidate.
    if (
      routeModel &&
      savedModels.includes(routeModel) &&
      !routeNeedsProviderSave({ name: savedName, enabledModels: savedModels }, routeModel)
    ) {
      emit("continueRoute", { provider: savedName, model: routeModel })
      return
    }

    emit("updated")
  } catch (e: any) {
    if (apiError.value) return
    const msg = getErrorMessage(e)
    apiError.value = msg
    toast.error(msg)
  } finally {
    inFlight.value = false
    saving.value = false
  }
}

/** Explicit "save and continue": one save attempt carrying the route intent. */
function onSaveAndContinue(model: string) {
  // Stale-model guard: the prompt's target must still be a selected model.
  if (saving.value || !enabledModels.value.includes(model)) return
  routeIntent.value = model
  void handleSubmit()
}

/**
 * Parent-side lock for the model list while `PUT` is pending: the child's
 * `disabled` prop only lands on the next render, so a badge/option activation
 * in the same tick as the save start is dropped here instead.
 */
function onEnabledModelsUpdate(next: string[]) {
  if (saving.value) return
  enabledModels.value = next
}
</script>

<template>
  <component :is="Modal.Root" :open="open" v-bind="modalRootProps" @update:open="onOpenChange">
    <component
      :is="Modal.Content"
      class="flex max-h-[85vh] flex-col overflow-hidden sm:max-w-2xl"
      :show-close-button="isDesktop ? !saving : undefined"
      @escape-key-down="preventDismissWhileSaving"
      @pointer-down-outside="preventDismissWhileSaving"
      @interact-outside="preventDismissWhileSaving"
    >
      <component :is="Modal.Header" class="shrink-0">
        <component :is="Modal.Title" class="flex items-center gap-1.5">
          {{ provider.name }}
          <Tooltip>
            <TooltipTrigger as-child>
              <Info class="text-muted-foreground h-3.5 w-3.5 cursor-help" />
            </TooltipTrigger>
            <TooltipContent side="top" class="max-w-xs font-normal break-words whitespace-normal">
              {{ $t("providers.editForm.description") }}
            </TooltipContent>
          </Tooltip>
        </component>
        <!-- Visually hidden, keeps the dialog description for assistive tech. -->
        <component :is="Modal.Description" class="sr-only">
          {{ $t("providers.editForm.description") }}
        </component>
      </component>

      <div
        v-if="apiError"
        class="mx-6 mb-2 shrink-0 rounded-md bg-red-50 px-3 py-2 text-sm text-red-500"
      >
        {{ apiError }}
      </div>

      <div class="min-w-0 flex-1 overflow-y-auto px-2 pb-4 sm:px-6" :aria-busy="inFlight">
        <!-- All four panels stay mounted: `ApisEditor` owns the `apis` draft and
             its `validate()`, so the model tab's "save and continue" must run
             the very same validation as the footer button. Unmounting a hidden
             panel would leave `apisEditor` null and silently skip that check
             (see ProviderAddForm, same layout). -->
        <!-- While the PUT is in flight (`inFlight`) the payload is already
             snapshotted, so every draft entry is locked: `inert` covers each
             panel subtree as a whole (native inputs, nested key / KV editors,
             reka triggers), while the tab strip above stays usable. The lock
             starts after validation so a rejected save can still be revealed;
             async writes that outlive the lock (probe backfill) are dropped at
             their own boundary. -->
        <Tabs default-value="basic" :unmount-on-hide="false">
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
            <div class="grid grid-cols-2 gap-4">
              <div class="flex items-center justify-between gap-4">
                <FieldLabel class="shrink-0">{{ $t("common.name") }}</FieldLabel>
                <Input
                  :model-value="provider.name"
                  disabled
                  class="bg-muted text-muted-foreground w-full max-w-56 min-w-0"
                />
              </div>

              <div class="flex items-center justify-between gap-4">
                <FieldLabel for="edit-timeout-secs" class="shrink-0">{{
                  $t("providers.form.timeoutLabel")
                }}</FieldLabel>
                <Input
                  id="edit-timeout-secs"
                  type="text"
                  inputmode="numeric"
                  :model-value="timeoutSecs"
                  class="w-24"
                  @input="timeoutSecs = ($event.target as HTMLInputElement).value"
                />
              </div>

              <ProviderBasicFields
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
            class="min-w-0 space-y-4 data-[state=inactive]:hidden"
            :inert="inFlight || undefined"
          >
            <ApisEditor
              ref="apisEditor"
              v-model="apis"
              v-model:fallback="fallback"
              :api-keys="apiKeys"
              :proxy-mode="proxyMode"
              :provider-headers="headersMap()"
              :locked="inFlight"
              raw-timeout-inputs
            />
          </TabsContent>

          <!-- ─── Tab: Models ─────────────────────────────────── -->
          <TabsContent
            value="models"
            force-mount
            class="space-y-3 data-[state=inactive]:hidden"
            :inert="inFlight || undefined"
          >
            <ProviderModelsTab
              :provider-name="provider.name"
              :protocol-sections="protocolSections"
              :probe-api="probeApi"
              :persisted-provider="{
                name: provider.name,
                enabledModels: provider.enabled_models,
              }"
              :disabled="saving"
              v-model:probe-kind="probeKind"
              :enabled-models="enabledModels"
              @update:enabled-models="onEnabledModelsUpdate"
              @fetch-models="onFetchModels"
              @test-model="onTestModel"
              @save-and-continue="onSaveAndContinue"
            />
          </TabsContent>

          <!-- ─── Tab: Advanced ───────────────────────────────── -->
          <TabsContent
            value="advanced"
            force-mount
            class="space-y-4 data-[state=inactive]:hidden"
            :inert="inFlight || undefined"
          >
            <ProviderAdvancedTab
              v-model:headers="headersList"
              v-model:body-overrides="bodyOverridesList"
              v-model:strip-fields="stripFieldsList"
              v-model:role-mappings="roleMappingsList"
              show-body-override-warning
              :role-mappings-description="$t('providers.advanced.roleMappingsDescriptionEdit')"
            />
          </TabsContent>
        </Tabs>
      </div>

      <component :is="Modal.Footer" class="shrink-0">
        <component :is="Modal.Close" as-child>
          <Button variant="outline" size="sm" :disabled="saving">
            {{ $t("common.cancel") }}
          </Button>
        </component>
        <Button size="sm" :disabled="saving" @click="handleSubmit">
          <Loader2 v-if="saving" class="h-3 w-3 animate-spin" />
          {{ saving ? $t("common.saving") : $t("common.save") }}
        </Button>
      </component>
    </component>
  </component>
</template>
