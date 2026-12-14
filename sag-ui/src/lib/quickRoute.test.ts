import assert from "node:assert/strict"
import { applyRouteNameInput, defaultRouteName, routeNeedsProviderSave } from "./quickRoute.ts"

// Boundary tests for the quick-route save gate.
//
// Mirrors the backend rule in `sag-admin/src/admin_routes.rs::validate_targets`:
// an unpublished provider needs a save, a persisted unrestricted provider
// (`enabled_models == []`) accepts any model, and a restricted provider only
// accepts models that are already in its saved list.

// An unpublished provider (Add form) always needs a save.
assert.equal(routeNeedsProviderSave(null, "gpt-4o"), true)
assert.equal(routeNeedsProviderSave(undefined, "gpt-4o"), true)

// A provider without a persisted name cannot be routed either.
assert.equal(routeNeedsProviderSave({ name: "", enabledModels: [] }, "gpt-4o"), true)
assert.equal(routeNeedsProviderSave({ name: "   ", enabledModels: ["gpt-4o"] }, "gpt-4o"), true)

// Unrestricted providers: any model is eligible without a config write, even a
// model that only exists as an unsaved draft.
assert.equal(routeNeedsProviderSave({ name: "openai", enabledModels: [] }, "gpt-4o"), false)
assert.equal(routeNeedsProviderSave({ name: "openai", enabledModels: [] }, "draft-only"), false)

// Restricted providers: only the persisted allowlist is eligible.
assert.equal(
  routeNeedsProviderSave(
    { name: "volc", enabledModels: ["deepseek-v4-flash"] },
    "deepseek-v4-flash",
  ),
  false,
)
assert.equal(
  routeNeedsProviderSave({ name: "volc", enabledModels: ["deepseek-v4-flash"] }, "glm-5"),
  true,
)
// The persisted list is the oracle — a draft-only model never counts as saved.
assert.equal(routeNeedsProviderSave({ name: "volc", enabledModels: ["a"] }, "b"), true)

// The default route name is provider-qualified, or bare when the provider name
// is still empty (Add form before typing a name).
assert.equal(defaultRouteName("volc", "deepseek-v4-flash"), "volc/deepseek-v4-flash")
assert.equal(defaultRouteName("", "gpt-4o"), "gpt-4o")

// The name draft follows the input only while no POST is pending. A save in
// flight keeps the submitted name: a same-tick keystroke (the input's `disabled`
// lands one render later) must not make the dialog describe a different route
// than the request being created.
assert.equal(applyRouteNameInput("volc/glm-5", "volc/glm-5x", false), "volc/glm-5x")
assert.equal(applyRouteNameInput("volc/glm-5", "volc/glm-5x", true), "volc/glm-5")
// Idle edits still clear / rewrite the name, including the empty draft.
assert.equal(applyRouteNameInput("volc/glm-5", "", false), "")
assert.equal(applyRouteNameInput("", "a", true), "")

console.log("quickRoute: all assertions passed")
