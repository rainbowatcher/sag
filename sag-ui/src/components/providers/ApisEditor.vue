<script setup lang="ts">
import { ChevronDown, ChevronRight, Info, Plus, X } from "@lucide/vue"
import { computed, nextTick, ref } from "vue"
import KvEditor from "@/components/KvEditor.vue"
import ProtocolProbePanel from "@/components/providers/ProtocolProbePanel.vue"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Separator } from "@/components/ui/separator"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import {
  catalogToDrafts,
  draftsToCatalog,
  kvToObject,
  type ApiDraft,
  type ApiDraftKvPair as KvPair,
} from "@/lib/apis-catalog"
import { t } from "@/lib/i18n"
import { isValidTimeoutSecs } from "@/lib/provider-timeout"
import type { ApiConfig, ApiKind, ProtocolApiKind, ProxyMode } from "@/types/api"

const props = defineProps<{
  modelValue: Partial<Record<ApiKind, ApiConfig>>
  fallback: ApiKind | null
  apiKeys?: string[]
  proxyMode?: ProxyMode
  providerHeaders?: Record<string, string>
  /**
   * Render the three timeout drafts as `type=text` (+ `inputmode=numeric`).
   * A `type=number` input exposes `""` for in-progress malformed text (`1e`),
   * so collapsing the advanced block would silently turn that draft into
   * "unset" and let it be submitted as omitted. Both provider forms opt in to
   * keep the raw text lossless; the numeric projection in `apis-catalog.ts`
   * still turns valid text such as `1e3` into `1000`.
   */
  rawTimeoutInputs?: boolean
  /**
   * A save in flight owns the catalog. The probe panel can be mid-request when
   * the save starts, so its backfill result must not rewrite the draft the
   * payload was snapshotted from (the visible controls are already inert).
   */
  locked?: boolean
}>()

const emit = defineEmits<{
  "update:modelValue": [value: Record<ApiKind, ApiConfig>]
  "update:fallback": [value: ApiKind | null]
}>()

const API_KIND_ORDER: ApiKind[] = [
  "chat_completions",
  "responses",
  "anthropic_messages",
  "systemone",
  "image",
]

// chat-IR 协议集合：systemone 与 image 不是 chat-IR provider，不能做 fallback、也不参与探针。
const PROTOCOL_KINDS = new Set<ApiKind>(["chat_completions", "responses", "anthropic_messages"])

/** Display labels for `ApiKind` sections, resolved through `t()` (locale-reactive). */
const apiKindLabels = computed<Record<ApiKind, string>>(() => ({
  chat_completions: t("providers.probe.protocolChat"),
  responses: t("providers.probe.protocolResponses"),
  anthropic_messages: t("providers.probe.protocolAnthropic"),
  systemone: t("providers.apis.kindSystemOne"),
  image: t("providers.apis.kindImage"),
}))

// reka-ui captures each `SelectItem`'s textContent once at mount and `SelectValue`
// renders that frozen string, so its default output never re-translates on a
// locale switch. This locale-reactive map feeds `SelectValue` an explicit slot
// label (same `t()` keys as the items) instead of the captured text.
const cacheControlLabels = computed<Record<"inherit" | "enable" | "disable", string>>(() => ({
  inherit: t("providers.apis.cacheInherit"),
  enable: t("common.enabled"),
  disable: t("common.disabled"),
}))

const DEFAULT_MODELS_ENDPOINT_HINTS: Record<ApiKind, string> = {
  chat_completions: "models",
  responses: "models",
  anthropic_messages: "v1/models",
  systemone: "models",
  image: "models",
}

const BASE_URL_PLACEHOLDER = "https://api.example.com/v1"

/**
 * Fresh draft for a kind being added, or back-filled by a probe. Delegates to
 * `catalogToDrafts` so blank and loaded drafts share one field mapping
 * (including the editor-local `uid` / `advancedOpen`).
 */
function draftFrom(kind: ApiKind, cfg?: ApiConfig): ApiDraft {
  const [draft] = catalogToDrafts({ [kind]: cfg ?? { base_url: "" } }, [kind])
  return draft
}

const timeoutInputType = computed(() => (props.rawTimeoutInputs ? "text" : "number"))
const timeoutInputMode = computed(() => (props.rawTimeoutInputs ? "numeric" : undefined))

const sections = ref<ApiDraft[]>(catalogToDrafts(props.modelValue, API_KIND_ORDER))
const fallbackValue = ref<ApiKind | null>(props.fallback ?? null)
const probeOpen = ref(false)

function sectionJsonError(d: ApiDraft): string | null {
  for (const { key, value } of d.model_overrides) {
    if (!key.trim() || !value.trim()) continue
    try {
      const parsed = JSON.parse(value.trim())
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        return t("providers.apis.validate.modelOverrideNotObject", { key: key.trim() })
      }
    } catch {
      return t("providers.apis.validate.modelOverrideInvalidJson", { key: key.trim() })
    }
  }
  return null
}

function emitAll() {
  // 整目录回写：受管 kind 完全由 `sections` 决定（删除即删除），`order` 之外的 key 原样透传。
  emit("update:modelValue", draftsToCatalog(sections.value, props.modelValue, API_KIND_ORDER))

  const protocols = sections.value.map((d) => d.kind).filter((k) => PROTOCOL_KINDS.has(k))
  if (protocols.length <= 1) {
    if (fallbackValue.value !== null) {
      fallbackValue.value = null
      emit("update:fallback", null)
    }
  } else if (fallbackValue.value && !protocols.includes(fallbackValue.value)) {
    fallbackValue.value = null
    emit("update:fallback", null)
  }
}

const availableKinds = computed(() =>
  API_KIND_ORDER.filter((kind) => !sections.value.some((d) => d.kind === kind)),
)

const protocolKeys = computed(() =>
  sections.value.map((d) => d.kind).filter((k) => PROTOCOL_KINDS.has(k)),
)

const filledBaseUrls = computed<Partial<Record<ProtocolApiKind, string>>>(() => {
  const out: Partial<Record<ProtocolApiKind, string>> = {}
  for (const d of sections.value) {
    if (PROTOCOL_KINDS.has(d.kind) && d.base_url.trim()) {
      out[d.kind as ProtocolApiKind] = d.base_url.trim()
    }
  }
  return out
})

const sectionHeaders = computed<Partial<Record<ProtocolApiKind, Record<string, string>>>>(() => {
  const out: Partial<Record<ProtocolApiKind, Record<string, string>>> = {}
  for (const d of sections.value) {
    if (PROTOCOL_KINDS.has(d.kind)) {
      out[d.kind as ProtocolApiKind] = kvToObject(d.headers)
    }
  }
  return out
})

function onProbeBackfill(items: { protocol: ProtocolApiKind; base_url: string }[]) {
  // Async write boundary: the probe was fired before the lock landed, so a
  // late result must be dropped instead of mutating a save's snapshot.
  if (draftLocked()) return
  for (const { protocol, base_url } of items) {
    const existing = sections.value.find((d) => d.kind === protocol)
    if (existing) {
      if (existing.base_url.trim() !== base_url) {
        updateSection(existing.uid, { base_url })
      }
    } else {
      sections.value.push(draftFrom(protocol, { base_url }))
    }
  }
  emitAll()
}

const newKind = ref<ApiKind | "">("")

/**
 * A save in flight owns the catalog: its payload is already snapshotted, so
 * every draft write is dropped — synchronous handlers included. The forms also
 * make the panels `inert` (user input never arrives), this guard keeps the
 * invariant independent of how the event reached the handler.
 */
function draftLocked(): boolean {
  return props.locked === true
}

function addSection() {
  if (draftLocked()) return
  const kind = newKind.value
  if (!kind) return
  sections.value.push(draftFrom(kind))
  newKind.value = ""
  emitAll()
}

function removeSection(uid: number) {
  if (draftLocked()) return
  sections.value = sections.value.filter((d) => d.uid !== uid)
  emitAll()
}

/** Single protocol: auto-selected visual state; multi: explicit fallback choice. */
const radioGroupValue = computed<ApiKind | undefined>(() => {
  if (protocolKeys.value.length === 1) return protocolKeys.value[0]
  return fallbackValue.value ?? undefined
})

function onFallbackChange(v: unknown) {
  if (draftLocked()) return
  if (protocolKeys.value.length <= 1) return
  const kind = (v as ApiKind) ?? null
  if (!kind || !PROTOCOL_KINDS.has(kind)) return
  fallbackValue.value = kind
  emit("update:fallback", kind)
}

function updateSection(uid: number, patch: Partial<ApiDraft>) {
  if (draftLocked()) return
  const idx = sections.value.findIndex((d) => d.uid === uid)
  if (idx === -1) return
  sections.value[idx] = { ...sections.value[idx], ...patch }
  emitAll()
}

function toggleAdvanced(uid: number) {
  const idx = sections.value.findIndex((d) => d.uid === uid)
  if (idx === -1) return
  sections.value[idx].advancedOpen = !sections.value[idx].advancedOpen
}

function stripFieldsText(d: ApiDraft): string {
  return d.strip_fields.join("\n")
}

function onStripFieldsChange(d: ApiDraft, raw: string) {
  updateSection(d.uid, { strip_fields: raw.split("\n") })
}

function numericValue(raw: string): string | undefined {
  return raw.trim() ? raw : undefined
}

// ── Blocking problems: one predicate behind both validate() and focus ──
/**
 * The three per-section timeout drafts, each with the control id and message it
 * owns. `provider-timeout.ts` decides validity — an advanced block being
 * collapsed must not hide an out-of-contract value (a fractional `1.5` typed
 * while it was open survives in the draft but has no native `step` check left).
 */
const TIMEOUT_FIELDS = [
  {
    key: "timeout_secs",
    idPrefix: "timeout",
    // 消息在求值时经 `t()` 重建（locale 切换后重新解析，与其它校验文案同口径）。
    message: (kind: string) => t("providers.apis.validate.timeoutPositiveInteger", { kind }),
  },
  {
    key: "chunk_timeout_secs",
    idPrefix: "chunk-timeout",
    message: (kind: string) => t("providers.apis.validate.chunkTimeoutPositiveInteger", { kind }),
  },
  {
    key: "ttfb_timeout_secs",
    idPrefix: "ttfb-timeout",
    message: (kind: string) => t("providers.apis.validate.ttfbTimeoutPositiveInteger", { kind }),
  },
] as const

interface SectionProblem {
  /** Draft the problem belongs to (also the owner of the advanced block). */
  draft: ApiDraft
  /** DOM id of the control to focus. */
  id: string
  /** `true` when the control only exists once the section's advanced block is open. */
  advanced: boolean
  message: string
}

/**
 * First blocking problem of the `apis` directory. `validate()` returns its
 * message and `focusFirstInvalid()` focuses its control, so the two can never
 * disagree about which section (and which field) is at fault.
 */
function firstSectionProblem(): SectionProblem | null {
  for (const d of sections.value) {
    const kind = apiKindLabels.value[d.kind]
    if (!d.base_url.trim()) {
      return {
        draft: d,
        id: `base-url-${d.uid}`,
        advanced: false,
        message: t("providers.apis.validate.baseUrlRequired", { kind }),
      }
    }
    const jsonError = sectionJsonError(d)
    if (jsonError) {
      return {
        draft: d,
        id: `base-url-${d.uid}`,
        advanced: true,
        message: t("providers.apis.validate.sectionPrefix", { kind, error: jsonError }),
      }
    }
    for (const field of TIMEOUT_FIELDS) {
      if (!isValidTimeoutSecs(d[field.key])) {
        return {
          draft: d,
          id: `${field.idPrefix}-${d.uid}`,
          advanced: true,
          message: field.message(kind),
        }
      }
    }
  }
  if (protocolKeys.value.length > 1 && !fallbackValue.value) {
    const first = sections.value.find((d) => PROTOCOL_KINDS.has(d.kind))
    if (first) {
      return {
        draft: first,
        id: `fallback-radio-${first.uid}`,
        advanced: false,
        message: t("providers.apis.validate.fallbackRequired"),
      }
    }
  }
  return null
}

function validate(): string | null {
  if (sections.value.length === 0) {
    return t("providers.apis.validate.atLeastOneSection")
  }
  return firstSectionProblem()?.message ?? null
}

// ── Error focus (used by the add form to route validation failures) ──
const root = ref<HTMLElement | null>(null)

function focusById(id: string): boolean {
  const el = root.value?.querySelector<HTMLElement>(`[id="${id}"]`) ?? null
  if (!el) return false
  el.focus()
  return true
}

/** Expand a section's advanced block so its inline error is rendered. */
async function openAdvanced(d: ApiDraft) {
  if (d.advancedOpen) return
  d.advancedOpen = true
  await nextTick()
}

/**
 * Focus the control behind the first message `validate()` would return, so the
 * caller can route the user to the offending field instead of only showing a
 * banner (a section's inputs live in this panel, some behind "advanced").
 * Returns `false` when nothing actionable exists.
 */
async function focusFirstInvalid(): Promise<boolean> {
  if (sections.value.length === 0) return focusById("api-kind-select")
  const problem = firstSectionProblem()
  if (!problem) return false
  if (problem.advanced) await openAdvanced(problem.draft)
  return focusById(problem.id)
}

defineExpose({ validate, focusFirstInvalid })
</script>

<template>
  <div ref="root" class="min-w-0 space-y-4">
    <div v-if="availableKinds.length > 0" class="flex items-center gap-2">
      <Select v-model="newKind">
        <SelectTrigger id="api-kind-select" class="w-56">
          <SelectValue :placeholder="$t('providers.apis.addSectionPlaceholder')">{{
            newKind ? apiKindLabels[newKind] : $t("providers.apis.addSectionPlaceholder")
          }}</SelectValue>
        </SelectTrigger>
        <SelectContent class="w-(--reka-select-trigger-width)">
          <SelectItem v-for="kind in availableKinds" :key="kind" :value="kind">
            {{ apiKindLabels[kind] }}
          </SelectItem>
        </SelectContent>
      </Select>
      <Button type="button" variant="outline" size="sm" :disabled="!newKind" @click="addSection">
        <Plus class="h-3.5 w-3.5" />
        {{ $t("providers.apis.addSection") }}
      </Button>
    </div>

    <div class="text-muted-foreground flex items-center gap-1.5 text-xs font-medium">
      {{ $t("providers.apis.fallbackProtocol") }}
      <Tooltip v-if="protocolKeys.length > 1 && !fallbackValue">
        <TooltipTrigger as-child>
          <Info class="text-muted-foreground h-3.5 w-3.5 cursor-help" />
        </TooltipTrigger>
        <TooltipContent side="top" class="max-w-xs font-normal break-words whitespace-normal">{{
          $t("providers.apis.selectFallback")
        }}</TooltipContent>
      </Tooltip>
    </div>

    <RadioGroup
      :model-value="radioGroupValue"
      class="space-y-3"
      @update:model-value="onFallbackChange"
    >
      <div v-for="d in sections" :key="d.uid" class="space-y-3 rounded-md border p-3">
        <div class="flex items-center gap-2">
          <RadioGroupItem
            v-if="PROTOCOL_KINDS.has(d.kind)"
            :id="`fallback-radio-${d.uid}`"
            :value="d.kind"
            :disabled="protocolKeys.length <= 1"
            :aria-label="$t('providers.apis.fallbackAria', { kind: apiKindLabels[d.kind] })"
          />
          <div class="flex min-w-0 flex-1 items-center gap-2">
            <Badge variant="outline" class="font-mono text-xs">
              {{ apiKindLabels[d.kind] }}
            </Badge>
            <span class="text-muted-foreground truncate font-mono text-xs">{{ d.base_url }}</span>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            class="ml-auto"
            :aria-label="$t('providers.apis.removeSection')"
            @click="removeSection(d.uid)"
          >
            <X class="h-3.5 w-3.5" />
          </Button>
        </div>

        <p v-if="d.kind === 'systemone'" class="text-muted-foreground text-xs">
          {{ $t("providers.apis.systemOneNoProbe") }}
        </p>

        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div class="flex items-center justify-between gap-4">
            <FieldLabel :for="`base-url-${d.uid}`" class="shrink-0">{{
              $t("providers.apis.baseUrlLabel")
            }}</FieldLabel>
            <Input
              :id="`base-url-${d.uid}`"
              :model-value="d.base_url"
              :placeholder="BASE_URL_PLACEHOLDER"
              class="w-full max-w-56 min-w-0 font-mono text-sm"
              @input="updateSection(d.uid, { base_url: ($event.target as HTMLInputElement).value })"
            />
          </div>
          <div class="flex items-center justify-between gap-4">
            <FieldLabel :for="`models-endpoint-${d.uid}`" class="shrink-0">{{
              $t("providers.apis.modelsEndpointLabel")
            }}</FieldLabel>
            <Input
              :id="`models-endpoint-${d.uid}`"
              :model-value="d.models_endpoint"
              :placeholder="DEFAULT_MODELS_ENDPOINT_HINTS[d.kind]"
              class="w-full max-w-56 min-w-0 font-mono text-sm"
              @input="
                updateSection(d.uid, { models_endpoint: ($event.target as HTMLInputElement).value })
              "
            />
          </div>
        </div>

        <Button type="button" variant="ghost" size="sm" class="px-2" @click="toggleAdvanced(d.uid)">
          <ChevronDown v-if="d.advancedOpen" class="h-3.5 w-3.5" />
          <ChevronRight v-else class="h-3.5 w-3.5" />
          {{ $t("providers.tabs.advanced") }}
        </Button>

        <div v-if="d.advancedOpen" class="space-y-4">
          <KvEditor
            :model-value="d.headers"
            :title="$t('providers.advanced.headersTitle')"
            :key-placeholder="$t('providers.advanced.headerKeyPlaceholder')"
            :value-placeholder="$t('common.value')"
            @update:model-value="(v) => updateSection(d.uid, { headers: v as KvPair[] })"
          />

          <Separator />

          <KvEditor
            :model-value="d.body_overrides"
            :title="$t('providers.advanced.bodyOverridesTitle')"
            key-placeholder="max_tokens"
            value-placeholder="4096"
            @update:model-value="(v) => updateSection(d.uid, { body_overrides: v as KvPair[] })"
          />

          <Separator />

          <div>
            <FieldLabel>{{ $t("providers.advanced.stripFieldsTitle") }}</FieldLabel>
            <textarea
              :value="stripFieldsText(d)"
              rows="2"
              class="border-input placeholder:text-muted-foreground focus-visible:ring-ring/50 flex min-h-16 w-full rounded-md border bg-transparent px-3 py-2 text-sm shadow-xs focus-visible:outline-none"
              placeholder="field_name"
              @input="onStripFieldsChange(d, ($event.target as HTMLTextAreaElement).value)"
            />
          </div>

          <Separator />

          <KvEditor
            :model-value="d.role_mappings"
            :title="$t('providers.advanced.roleMappingsTitle')"
            key-placeholder="developer"
            value-placeholder="system"
            @update:model-value="(v) => updateSection(d.uid, { role_mappings: v as KvPair[] })"
          />

          <Separator />

          <div class="space-y-1">
            <KvEditor
              :model-value="d.model_overrides"
              :title="$t('providers.apis.modelOverridesTitle')"
              key-placeholder="model-name"
              value-placeholder='{"max_tokens": 4096}'
              @update:model-value="(v) => updateSection(d.uid, { model_overrides: v as KvPair[] })"
            />
            <p v-if="sectionJsonError(d)" class="text-destructive text-xs">
              {{ sectionJsonError(d) }}
            </p>
          </div>

          <Separator />

          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div class="flex items-center justify-between gap-4">
              <FieldLabel :for="`cache-ctl-${d.uid}`" class="shrink-0">{{
                $t("providers.apis.cacheControl")
              }}</FieldLabel>
              <div class="w-44">
                <Select
                  :model-value="d.anthropic_cache_control"
                  @update:model-value="
                    (v) =>
                      updateSection(d.uid, {
                        anthropic_cache_control: v as 'inherit' | 'enable' | 'disable',
                      })
                  "
                >
                  <SelectTrigger :id="`cache-ctl-${d.uid}`" class="w-full">
                    <SelectValue>{{ cacheControlLabels[d.anthropic_cache_control] }}</SelectValue>
                  </SelectTrigger>
                  <SelectContent class="w-(--reka-select-trigger-width)">
                    <SelectItem value="inherit">{{ $t("providers.apis.cacheInherit") }}</SelectItem>
                    <SelectItem value="enable">{{ $t("common.enabled") }}</SelectItem>
                    <SelectItem value="disable">{{ $t("common.disabled") }}</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div class="flex items-center justify-between gap-4">
              <FieldLabel :for="`timeout-${d.uid}`" class="shrink-0">{{
                $t("providers.form.timeoutLabel")
              }}</FieldLabel>
              <Input
                :id="`timeout-${d.uid}`"
                :type="timeoutInputType"
                :inputmode="timeoutInputMode"
                :model-value="d.timeout_secs"
                class="w-24"
                :placeholder="$t('common.inherit')"
                @input="
                  updateSection(d.uid, {
                    timeout_secs: numericValue(($event.target as HTMLInputElement).value) ?? '',
                  })
                "
              />
            </div>
            <div class="flex items-center justify-between gap-4">
              <FieldLabel :for="`chunk-timeout-${d.uid}`" class="shrink-0">{{
                $t("providers.apis.chunkTimeout")
              }}</FieldLabel>
              <Input
                :id="`chunk-timeout-${d.uid}`"
                :type="timeoutInputType"
                :inputmode="timeoutInputMode"
                :model-value="d.chunk_timeout_secs"
                class="w-24"
                :placeholder="$t('common.inherit')"
                @input="
                  updateSection(d.uid, {
                    chunk_timeout_secs:
                      numericValue(($event.target as HTMLInputElement).value) ?? '',
                  })
                "
              />
            </div>
            <div class="flex items-center justify-between gap-4">
              <FieldLabel :for="`ttfb-timeout-${d.uid}`" class="shrink-0">{{
                $t("providers.apis.ttfbTimeout")
              }}</FieldLabel>
              <Input
                :id="`ttfb-timeout-${d.uid}`"
                :type="timeoutInputType"
                :inputmode="timeoutInputMode"
                :model-value="d.ttfb_timeout_secs"
                class="w-24"
                :placeholder="$t('common.inherit')"
                @input="
                  updateSection(d.uid, {
                    ttfb_timeout_secs:
                      numericValue(($event.target as HTMLInputElement).value) ?? '',
                  })
                "
              />
            </div>
          </div>
        </div>
      </div>
    </RadioGroup>

    <p v-if="sections.length === 0" class="text-destructive text-xs">
      {{ $t("providers.apis.atLeastOneSection") }}
    </p>

    <Separator />

    <div class="space-y-2">
      <Button
        type="button"
        variant="ghost"
        class="w-full justify-between px-2"
        @click="probeOpen = !probeOpen"
      >
        <span class="flex items-center gap-1.5">
          {{ $t("providers.apis.protocolProbeSupport") }}
          <Tooltip>
            <TooltipTrigger as-child>
              <Info class="text-muted-foreground h-3.5 w-3.5 cursor-help" @click.stop />
            </TooltipTrigger>
            <TooltipContent side="top" class="max-w-xs font-normal break-words whitespace-normal">
              <span class="block">{{ $t("providers.probe.description") }}</span>
              <span class="mt-1.5 block">
                {{ $t("providers.probe.modelHintLead")
                }}<strong>{{ $t("providers.probe.applyAll") }}</strong
                >{{ $t("providers.probe.modelHintTail") }}
              </span>
            </TooltipContent>
          </Tooltip>
        </span>
        <ChevronDown v-if="probeOpen" class="h-3.5 w-3.5" />
        <ChevronRight v-else class="h-3.5 w-3.5" />
      </Button>
      <ProtocolProbePanel
        v-show="probeOpen"
        :filled-base-urls="filledBaseUrls"
        :section-headers="sectionHeaders"
        :api-keys="apiKeys ?? []"
        :proxy-mode="proxyMode ?? 'inherit'"
        :headers="providerHeaders ?? {}"
        @backfill="onProbeBackfill"
      />
    </div>
  </div>
</template>
