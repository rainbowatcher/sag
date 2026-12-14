<script setup lang="ts">
import { GitBranch, Loader2, Plus, RefreshCw, Trash2, Zap } from "@lucide/vue"
import { computed, nextTick, ref, watch } from "vue"
import Combobox from "@/components/Combobox.vue"
import QuickRouteDialog from "@/components/providers/QuickRouteDialog.vue"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Item, ItemActions, ItemContent, ItemGroup, ItemTitle } from "@/components/ui/item"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { routeNeedsProviderSave } from "@/lib/quickRoute"
import type { PersistedRouteProvider } from "@/lib/quickRoute"

const UNLABELED = "—"

function modelLabel(item: Record<string, unknown>): string {
  const raw = item.id ?? item.name ?? item.model ?? Object.values(item)[0]
  return typeof raw === "string" && raw !== "" ? raw : UNLABELED
}

export interface ModelTestState {
  loading: boolean
  error: string
  data?: { key_prefix: string; success: boolean; message: string }[]
}

const props = withDefaults(
  defineProps<{
    providerName?: string
    enabledModels: string[]
    upstreamModels: Record<string, unknown>[]
    upstreamModelsLoading: boolean
    upstreamModelsError: string
    modelTestStates?: Record<string, ModelTestState | undefined>
    disabled?: boolean
    /**
     * The **persisted** provider (saved name + saved `enabled_models`), or
     * `null` while it is still a draft (Add form). Route eligibility is read
     * from this — never from the mutable draft name or `store.providers`, which
     * is fetched with a server-side `?apis=` filter.
     */
    persistedProvider?: PersistedRouteProvider | null
  }>(),
  {
    providerName: "",
    modelTestStates: undefined,
    disabled: false,
    persistedProvider: null,
  },
)

const emit = defineEmits<{
  "update:enabledModels": [value: string[]]
  fetchModels: []
  testModel: [model: string]
  /** The user confirmed the pre-save prompt for `model` (one attempt). */
  saveAndContinue: [model: string]
}>()

// ── Quick Create Route ─────────────────────────────
const routeToCreate = ref<string | null>(null)
// Model awaiting an explicit pre-save confirmation (inline prompt in this tab).
const pendingSaveModel = ref<string | null>(null)

/**
 * Per-model entry: either open the route confirmation directly (the persisted
 * provider can already serve this model) or ask for an explicit save first.
 */
function openRouteFlow(model: string) {
  if (routeNeedsProviderSave(props.persistedProvider, model)) {
    pendingSaveModel.value = model
    void nextTick(() => document.getElementById("quick-route-save-confirm")?.focus())
    return
  }
  routeToCreate.value = model
}

/** Close the prompt *before* the parent runs validation, so its errors/focus
 * land on visible controls instead of behind this scoped prompt. */
function confirmSaveAndContinue() {
  const model = pendingSaveModel.value
  pendingSaveModel.value = null
  // The row may have been removed (row delete or combobox edit) between showing
  // the prompt and this click. An allowlist that ended up empty means
  // "unrestricted" for the backend, not permission to route a candidate the
  // user just deleted — so membership is re-checked here, not only on removal.
  if (!model || !props.enabledModels.includes(model)) return
  emit("saveAndContinue", model)
}

// Keep the prompt in sync with the selected models: a vanished target cancels
// the pending continuation (the save must never run for a removed model).
watch(
  () => props.enabledModels,
  (models) => {
    if (pendingSaveModel.value && !models.includes(pendingSaveModel.value)) {
      pendingSaveModel.value = null
    }
  },
)

// ── Internal state ─────────────────────────────────
const customModel = ref("")

const upstreamModelNames = computed(
  () =>
    new Set(props.upstreamModels.map((m) => modelLabel(m)).filter((label) => label !== UNLABELED)),
)
const hasFetchedUpstream = computed(() => props.upstreamModels.length > 0)

function isModelMissingFromUpstream(model: string): boolean {
  return hasFetchedUpstream.value && !upstreamModelNames.value.has(model)
}

const hasFetched = ref(false)

watch(
  () => props.upstreamModels,
  (models) => {
    if (models.length > 0) hasFetched.value = true
  },
)

const comboboxOptions = computed(() => {
  const upstreamList: { value: string; label: string }[] = []
  for (const m of props.upstreamModels) {
    const val = modelLabel(m)
    // Skip unlabeled placeholders — they must not become selectable keys.
    if (val === UNLABELED) continue
    upstreamList.push({ value: val, label: val })
  }
  const existingSet = new Set(upstreamList.map((o) => o.value))

  const missingList: { value: string; label: string; warning?: boolean }[] = []
  if (hasFetchedUpstream.value) {
    for (const m of props.enabledModels) {
      if (!existingSet.has(m)) {
        missingList.push({
          value: m,
          label: m,
          warning: true,
        })
      }
    }
  }

  return [...missingList, ...upstreamList]
})

function onComboboxOpen() {
  if (!hasFetched.value && !props.upstreamModelsLoading && props.upstreamModels.length === 0) {
    hasFetched.value = true
    emit("fetchModels")
  }
}

function handleManualRefresh() {
  hasFetched.value = true
  emit("fetchModels")
}

function addCustomModel() {
  const trimmed = customModel.value.trim()
  if (trimmed && !props.enabledModels.includes(trimmed)) {
    emit("update:enabledModels", [...props.enabledModels, trimmed])
  }
  customModel.value = ""
}

function removeModel(name: string) {
  emit(
    "update:enabledModels",
    props.enabledModels.filter((m) => m !== name),
  )
}
</script>

<template>
  <div class="space-y-3">
    <p v-if="enabledModels.length === 0" class="text-muted-foreground text-xs">
      {{ $t("providers.models.noRestriction") }}
    </p>

    <ItemGroup v-if="enabledModels.length > 0" class="overflow-hidden rounded-md border">
      <Item
        v-for="model in enabledModels"
        :key="model"
        size="sm"
        class="border-border/40 flex-nowrap rounded-none border-b px-2 py-0.5 last:border-b-0"
        :class="{
          'text-muted-foreground bg-amber-500/10 dark:bg-amber-500/15':
            isModelMissingFromUpstream(model),
        }"
      >
        <ItemContent class="min-w-0 flex-1 flex-row items-center gap-2">
          <ItemTitle
            class="min-w-0 flex-1 truncate font-mono text-sm"
            :class="{
              'font-medium text-amber-700 dark:text-amber-300': isModelMissingFromUpstream(model),
            }"
          >
            {{ model }}
          </ItemTitle>
        </ItemContent>

        <ItemActions class="flex-none gap-1">
          <Tooltip v-if="modelTestStates">
            <TooltipTrigger as-child>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                :disabled="disabled || modelTestStates[model]?.loading"
                :class="
                  modelTestStates[model]?.data?.length
                    ? modelTestStates[model]!.data![0].success
                      ? 'text-green-500'
                      : 'text-destructive'
                    : ''
                "
                @click="emit('testModel', model)"
              >
                <Loader2 v-if="modelTestStates[model]?.loading" class="h-3 w-3 animate-spin" />
                <Zap v-else class="h-3 w-3" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom" align="end" class="max-w-xs">
              <template v-if="modelTestStates[model]?.data">
                <div
                  v-for="r in modelTestStates[model]!.data"
                  :key="r.key_prefix"
                  class="break-words whitespace-normal"
                >
                  <span :class="r.success ? 'text-green-300' : 'text-red-300'">{{
                    r.success ? "✓" : "✗"
                  }}</span>
                  {{ r.key_prefix }}: {{ r.message }}
                </div>
              </template>
              <template v-else-if="modelTestStates[model]?.error">
                <div class="break-words whitespace-normal text-red-300">
                  {{ modelTestStates[model]!.error }}
                </div>
              </template>
              <template v-else> {{ $t("providers.models.clickToTest") }} </template>
            </TooltipContent>
          </Tooltip>

          <Tooltip>
            <TooltipTrigger as-child>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                :title="$t('providers.models.createRouteTitle')"
                :aria-label="$t('providers.models.createRouteTitle')"
                :disabled="disabled"
                @click.stop="openRouteFlow(model)"
              >
                <GitBranch class="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom" align="end" class="text-xs">
              {{
                providerName
                  ? $t("providers.models.createRouteHint", { provider: providerName, model })
                  : $t("providers.models.createRouteHintDraft", { model })
              }}
            </TooltipContent>
          </Tooltip>

          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            :disabled="disabled"
            @click="removeModel(model)"
          >
            <Trash2 class="text-destructive h-3 w-3" />
          </Button>
        </ItemActions>
      </Item>
    </ItemGroup>

    <!-- Scoped pre-save prompt: the route needs a persisted provider/target, so
         the save happens only after this explicit confirmation ("save and
         continue"), never as a side effect of clicking the route icon. -->
    <div
      v-if="pendingSaveModel"
      role="alertdialog"
      aria-labelledby="quick-route-save-title"
      class="rounded-md border border-amber-500/40 bg-amber-500/10 p-3"
      @keydown.esc.stop.prevent="pendingSaveModel = null"
    >
      <p id="quick-route-save-title" class="text-sm font-medium">
        {{ $t("providers.models.routeNeedsSaveTitle") }}
      </p>
      <p class="text-muted-foreground mt-1 text-xs break-words whitespace-normal">
        {{
          persistedProvider
            ? $t("providers.models.routeNeedsSaveDesc", {
                provider: persistedProvider.name,
                model: pendingSaveModel,
              })
            : $t("providers.models.routeNeedsSaveDescUnsaved", { model: pendingSaveModel })
        }}
      </p>
      <div class="mt-2 flex justify-end gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          :disabled="disabled"
          @click="pendingSaveModel = null"
        >
          {{ $t("common.cancel") }}
        </Button>
        <Button
          id="quick-route-save-confirm"
          type="button"
          size="sm"
          :disabled="disabled"
          @click="confirmSaveAndContinue"
        >
          {{ $t("providers.models.saveAndContinue") }}
        </Button>
      </div>
    </div>

    <!-- Multi-select model combobox -->
    <div class="min-w-0">
      <Combobox
        :model-value="enabledModels"
        :options="comboboxOptions"
        :placeholder="$t('providers.models.selectPlaceholder')"
        :search-placeholder="$t('providers.models.searchPlaceholder')"
        :empty-text="$t('providers.models.emptyText')"
        :loading="upstreamModelsLoading"
        :disabled="disabled"
        multiple
        @open="onComboboxOpen"
        @update:model-value="(v) => emit('update:enabledModels', v as string[])"
      />
    </div>

    <!-- Custom model input -->
    <div class="flex items-center gap-2">
      <Input
        :model-value="customModel"
        :placeholder="$t('providers.models.customPlaceholder')"
        class="flex-1"
        :disabled="disabled"
        @update:model-value="customModel = String($event)"
      />
      <Button
        type="button"
        variant="outline"
        size="sm"
        :disabled="disabled || !customModel.trim()"
        @click="addCustomModel"
      >
        <Plus class="h-3.5 w-3.5" />
        {{ $t("providers.models.add") }}
      </Button>
    </div>

    <!-- Refresh + loading / error -->
    <div class="flex items-center gap-2">
      <Button
        type="button"
        variant="outline"
        size="sm"
        :disabled="disabled || upstreamModelsLoading"
        @click="handleManualRefresh"
      >
        <Loader2 v-if="upstreamModelsLoading" class="h-3.5 w-3.5 animate-spin" />
        <RefreshCw v-else class="h-3.5 w-3.5" />
        {{ $t("providers.models.refresh") }}
      </Button>
      <div v-if="upstreamModelsLoading" class="text-muted-foreground text-xs">
        {{ $t("providers.models.loadingModels") }}
      </div>
    </div>

    <div v-if="upstreamModelsError" class="rounded-md bg-red-50 px-2 py-1 text-xs text-red-500">
      {{ upstreamModelsError }}
    </div>

    <!-- ── Quick Create Route Confirmation Dialog / Drawer ──── -->
    <QuickRouteDialog
      :open="routeToCreate !== null"
      :provider-name="providerName"
      :model="routeToCreate ?? ''"
      @update:open="
        (v) => {
          if (!v) routeToCreate = null
        }
      "
    />
  </div>
</template>
