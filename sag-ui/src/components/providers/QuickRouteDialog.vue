<script setup lang="ts">
import { Info, Loader2 } from "@lucide/vue"
import { computed, ref, watch } from "vue"
import { toast } from "vue-sonner"
import { Button } from "@/components/ui/button"
import { FieldLabel } from "@/components/ui/field"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useResponsiveModal } from "@/composables/useResponsiveModal"
import { t } from "@/lib/i18n"
import { defaultRouteName, applyRouteNameInput } from "@/lib/quickRoute"
import { getErrorMessage } from "@/lib/utils"
import { useRouteStore } from "@/stores/routes"
import type { CreateRoutePayload } from "@/types/api"

const props = defineProps<{
  open: boolean
  providerName: string
  model: string
}>()

const emit = defineEmits<{
  "update:open": [value: boolean]
}>()

const { isDesktop, Modal } = useResponsiveModal()
const routeStore = useRouteStore()

const customRouteName = ref("")
const creatingRoute = ref(false)

const isRouteNameEmpty = computed(() => !customRouteName.value.trim())

const isRouteExisting = computed(() => {
  const name = customRouteName.value.trim()
  if (!name) return false
  return routeStore.routes.some((r) => r.model_name === name)
})

const canConfirmRoute = computed(() => {
  return !isRouteNameEmpty.value && !isRouteExisting.value && !creatingRoute.value
})

// Prefill on every open so a second quick-create starts from the new target
// instead of the previous draft name.
watch(
  () => props.open,
  (open) => {
    if (!open) return
    customRouteName.value = defaultRouteName(props.providerName, props.model)
    if (routeStore.routes.length === 0) void routeStore.fetchRoutes()
  },
  { immediate: true },
)

function onOpenChange(v: boolean) {
  // A pending POST owns the dialog: the result (success or failure) belongs to
  // this dialog generation, so Escape / overlay / close button / drawer drag
  // must not unmount it mid-flight and let the stale result close whatever the
  // user opened next.
  if (!v && creatingRoute.value) return
  if (!v) emit("update:open", false)
}

function preventDismissWhileCreating(event: Event) {
  if (creatingRoute.value) event.preventDefault()
}

/**
 * Name draft write.
 *
 * `disabled` only lands on the next render, so a same-tick keystroke (an IME
 * commit racing Enter, a fast paste) must be dropped here. The input is a
 * **fully controlled** native `<input>` (`:value` + this handler) instead of
 * `ui/input`'s passive local model: the latter keeps its own copy of the text,
 * so a dropped write would survive in the DOM and the child's state — the
 * visible name, the pending `POST /api/routes` and a later retry would then
 * disagree, and the rejected text could come back on the next edit.
 *
 * Hence the native value is put back as well, which keeps draft = DOM = payload.
 * The class list mirrors `ui/input/Input.vue` (generated component, not edited).
 */
function onRouteNameInput(event: Event) {
  const input = event.target as HTMLInputElement
  const next = applyRouteNameInput(customRouteName.value, input.value, creatingRoute.value)
  if (input.value !== next) input.value = next
  customRouteName.value = next
}

// Vaul gates drag / overlay / Escape behind `dismissible`; the desktop Dialog
// needs its own guards (bound on the content below).
const modalRootProps = computed(() =>
  isDesktop.value ? {} : { dismissible: !creatingRoute.value },
)

async function confirmCreateRoute() {
  if (!props.providerName || !props.model) return
  // The button's `disabled` only lands after a re-render: a same-tick double
  // click (or Enter + click) must not POST the route twice.
  if (creatingRoute.value) return
  const routeName = customRouteName.value.trim()
  if (!routeName || isRouteExisting.value) return

  creatingRoute.value = true
  try {
    // Captured before the await: the payload target can never drift to another
    // provider/model while the request is in flight.
    const provider = props.providerName
    const model = props.model
    const payload: CreateRoutePayload = {
      model_name: routeName,
      strategy: "sticky_failover",
      targets: [
        {
          provider,
          real_model: model,
          priority: 0,
        },
      ],
    }
    await routeStore.createRoute(payload)
    toast.success(t("routes.toast.created", { name: routeName }))
    emit("update:open", false)
    await routeStore.fetchRoutes()
  } catch (e: any) {
    // Keep the dialog and the typed name: a failed route is retried as a
    // route, never by resending the provider save.
    toast.error(getErrorMessage(e, t("routes.toast.createFailed")))
  } finally {
    creatingRoute.value = false
  }
}
</script>

<template>
  <component :is="Modal.Root" :open="open" v-bind="modalRootProps" @update:open="onOpenChange">
    <component
      :is="Modal.Content"
      class="sm:max-w-md"
      :show-close-button="isDesktop ? !creatingRoute : undefined"
      @escape-key-down="preventDismissWhileCreating"
      @pointer-down-outside="preventDismissWhileCreating"
      @interact-outside="preventDismissWhileCreating"
    >
      <component :is="Modal.Header">
        <component :is="Modal.Title" class="flex items-center gap-1.5">
          {{ $t("providers.models.createRouteDialogTitle") }}
          <Tooltip>
            <TooltipTrigger as-child>
              <Info class="text-muted-foreground h-3.5 w-3.5 cursor-help" />
            </TooltipTrigger>
            <TooltipContent side="top" class="max-w-xs font-normal break-words whitespace-normal">
              {{ $t("providers.models.createRouteDescLead")
              }}<span class="text-foreground font-mono font-medium"
                >{{ providerName }}/{{ model }}</span
              >{{ $t("providers.models.createRouteDescTail") }}
            </TooltipContent>
          </Tooltip>
        </component>
        <!-- Visually hidden, keeps the dialog description for assistive tech. -->
        <component :is="Modal.Description" class="sr-only">
          {{ $t("providers.models.createRouteDescLead") }}{{ providerName }}/{{ model
          }}{{ $t("providers.models.createRouteDescTail") }}
        </component>
      </component>

      <div class="space-y-2 px-4 py-2 sm:px-0">
        <div class="flex items-center justify-between gap-4">
          <FieldLabel for="quick-route-name" class="shrink-0">{{
            $t("providers.models.routeNameLabel")
          }}</FieldLabel>
          <input
            id="quick-route-name"
            :value="customRouteName"
            :disabled="creatingRoute"
            :placeholder="$t('providers.models.routeNamePlaceholder')"
            class="border-input placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-ring/50 aria-invalid:ring-destructive/20 dark:aria-invalid:ring-destructive/40 aria-invalid:border-destructive flex h-9 w-full max-w-56 min-w-0 rounded-md border bg-transparent px-3 py-1 font-mono text-sm shadow-sm transition-colors focus-visible:ring-3 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
            @input="onRouteNameInput"
            @keydown.enter.prevent="canConfirmRoute && confirmCreateRoute()"
          />
        </div>
        <p v-if="isRouteExisting" class="text-destructive text-xs">
          {{ $t("providers.models.routeExists", { name: customRouteName.trim() }) }}
        </p>
      </div>

      <component :is="Modal.Footer">
        <Button variant="outline" size="sm" :disabled="creatingRoute" @click="onOpenChange(false)">
          {{ $t("common.cancel") }}
        </Button>
        <Button size="sm" :disabled="!canConfirmRoute" @click="confirmCreateRoute">
          <Loader2 v-if="creatingRoute" class="h-3 w-3 animate-spin" />
          {{ creatingRoute ? $t("providers.models.creating") : $t("common.confirm") }}
        </Button>
      </component>
    </component>
  </component>
</template>
