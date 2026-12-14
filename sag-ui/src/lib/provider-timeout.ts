/**
 * `*_timeout_secs` 校验的唯一实现，供两个 provider 表单共用。
 *
 * 字段本身是**可选**的（缺省 = 继承 / provider 默认值），一旦填写后端按 `u64`
 * 收下并拒绝 `0`：
 * - `sag-admin/src/admin_providers.rs` 的 `timeout_secs: u64` —— 无符号整数，
 *   `-1` / `1.5` 不是「被 clamp」，而是反序列化失败（422）；
 * - `sag-config/src/config.rs` —— `apis.<kind>` 的 `timeout_secs` /
 *   `chunk_timeout_secs` / `ttfb_timeout_secs` 为 `Some(0)`、以及 provider 级
 *   `timeout_secs == 0` 都是配置错误（"must be greater than 0"）。
 *
 * 判据只看「这段原文最终会变成什么数字」：接受 `Number()` 能解析且结果为
 * **安全范围内的正整数**的写法（`30`、` 30 `、`1e3`、`0x10`），因为
 * `sag-ui/src/lib/apis-catalog.ts` 的既有投影（`Number(trimmed)`）也会把
 * `1e3` 变成 `1000`。半截 / 畸形原文（`1e`、`1.5`、`-1`、`0`、`30s`）一律拒绝，
 * 于是「校验放过的原文」与「真正下发的数字」永远一致。
 *
 * 上界取 `Number.MAX_SAFE_INTEGER`：[`u64::MAX`] 无法在 JSON number 里精确表示，
 * 超过安全整数范围的值会被编码器悄悄取整，所以宁可在表单里拒掉。
 */
export type TimeoutParse = { kind: "unset" } | { kind: "invalid" } | { kind: "set"; value: number }

/**
 * Parse a raw timeout (`ApisEditor` / 基础 tab 里都是输入框原文) against the
 * backend contract: unset / a positive integer that fits a `u64`.
 */
export function parseTimeoutSecs(raw: string | number | null | undefined): TimeoutParse {
  if (raw === undefined || raw === null) return { kind: "unset" }
  if (typeof raw === "number") {
    return Number.isSafeInteger(raw) && raw > 0 ? { kind: "set", value: raw } : { kind: "invalid" }
  }
  const trimmed = raw.trim()
  if (!trimmed) return { kind: "unset" }
  const value = Number(trimmed)
  return Number.isSafeInteger(value) && value > 0 ? { kind: "set", value } : { kind: "invalid" }
}

/** `true` for unset / valid; `false` 仅表示「填了但不合法」。 */
export function isValidTimeoutSecs(raw: string | number | null | undefined): boolean {
  return parseTimeoutSecs(raw).kind !== "invalid"
}

/** 下发用值：unset 与 invalid 一律 `undefined`（越界值不交给后端）。 */
export function timeoutSecsValue(raw: string | number | null | undefined): number | undefined {
  const parsed = parseTimeoutSecs(raw)
  return parsed.kind === "set" ? parsed.value : undefined
}
