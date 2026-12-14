/**
 * Eligibility for the per-model "quick create route" entry.
 *
 * The admin API only accepts a route target whose provider already exists and
 * — when that provider declares `enabled_models` — whose model is in the
 * persisted list (`sag-admin/src/admin_routes.rs::validate_targets`). An empty
 * list means "unrestricted", so a brand-new draft model can be routed without
 * writing the config at all.
 *
 * Eligibility is therefore computed from the **persisted** provider (its saved
 * name + saved `enabled_models`) plus the clicked model. The mutable draft name
 * and the filtered `store.providers` list are both unreliable: the provider
 * list is fetched with a server-side `?apis=` filter, so a provider can be
 * present in the config while missing from the store.
 *
 * Pure functions and type-only imports only, so the node test runner can load
 * this file directly through `node --experimental-strip-types`.
 */

/** The persisted slice of a provider that decides route target eligibility. */
export interface PersistedRouteProvider {
  /** Persisted provider name — the save target, never the draft name. */
  name: string
  /** `enabled_models` as currently saved; empty means unrestricted. */
  enabledModels: string[]
}

/** A provider+model pair chosen for quick route creation. */
export interface QuickRouteTarget {
  provider: string
  model: string
}

/**
 * Whether creating a route for `model` needs the provider to be saved first.
 *
 * `null` / `undefined` means the provider is not persisted yet (the Add form),
 * which always needs a save: the route endpoint would answer
 * `provider '<draft>' not found` otherwise. When it is persisted, only a
 * restricted provider whose saved list lacks the model needs a save — an empty
 * list accepts every model.
 */
export function routeNeedsProviderSave(
  persisted: PersistedRouteProvider | null | undefined,
  model: string,
): boolean {
  if (!persisted || persisted.name.trim() === "") return true
  if (persisted.enabledModels.length === 0) return false
  return !persisted.enabledModels.includes(model)
}

/** Default route name prefilled in the quick-create confirmation. */
export function defaultRouteName(provider: string, model: string): string {
  return provider ? `${provider}/${model}` : model
}

/**
 * Draft value for the route-name input.
 *
 * Writes are dropped while the create POST is pending: `disabled` only lands on
 * the next render, so a same-tick keystroke would otherwise rewrite the name the
 * in-flight request was built from, and the dialog would show a name that does
 * not match the route being created.
 */
export function applyRouteNameInput(current: string, incoming: string, creating: boolean): string {
  return creating ? current : incoming
}
