<script setup lang="ts">
import { Plus, X } from "@lucide/vue"
import { ref } from "vue"
import { Button } from "@/components/ui/button"
import { FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"

const props = withDefaults(
  defineProps<{
    apiKeys: string[]
    disabled?: boolean
  }>(),
  {
    disabled: false,
  },
)

const emit = defineEmits<{
  "update:apiKeys": [value: string[]]
}>()

function addApiKey() {
  emit("update:apiKeys", [...props.apiKeys, ""])
}

function removeApiKey(idx: number) {
  const next = props.apiKeys.filter((_, i) => i !== idx)
  if (next.length === 0) next.push("")
  emit("update:apiKeys", next)
}

function updateApiKey(idx: number, value: string) {
  const next = props.apiKeys.map((k, i) => (i === idx ? value : k))
  emit("update:apiKeys", next)
}

const root = ref<HTMLElement | null>(null)

/**
 * Focus the first key input. Used by the form to reveal the control a
 * validation error refers to (the keys live in the Basic tab).
 */
function focusFirstKey() {
  const input = root.value?.querySelector("input")
  input?.focus()
  return !!input
}

defineExpose({ focusFirstKey })
</script>

<template>
  <div ref="root" class="space-y-2">
    <FieldLabel>{{ $t("settings.auth.apiKeysLabel") }}</FieldLabel>
    <div v-for="(_, idx) in apiKeys" :key="idx" class="flex items-center gap-2">
      <Input
        type="password"
        :model-value="apiKeys[idx]"
        :placeholder="$t('settings.auth.keyPlaceholder', { index: idx + 1 })"
        class="flex-1"
        :disabled="disabled"
        @input="updateApiKey(idx, ($event.target as HTMLInputElement).value)"
      />
      <!-- `type="button"`: a bare `<Button>` renders `type=submit`, so removing a
           key inside a `<form>` submitted the whole provider form. -->
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        :disabled="disabled"
        @click="removeApiKey(idx)"
      >
        <X class="h-3.5 w-3.5" />
      </Button>
    </div>
    <Button type="button" variant="outline" size="sm" :disabled="disabled" @click="addApiKey">
      <Plus class="h-3.5 w-3.5" />
      {{ $t("settings.auth.addKey") }}
    </Button>
  </div>
</template>
