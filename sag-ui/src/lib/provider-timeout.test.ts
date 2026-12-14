import assert from "node:assert/strict"
import { isValidTimeoutSecs, parseTimeoutSecs, timeoutSecsValue } from "./provider-timeout.ts"

// `*_timeout_secs` 的后端契约：可选；填了就必须是能放进 `u64` 的正整数
// (`sag-config/src/config.rs` 拒绝 `Some(0)`，`sag-admin/src/admin_providers.rs`
// 按 `u64` 反序列化，故 `-1` / `1.5` 是 422 而不是被 clamp)。
// 判据必须与 `apis-catalog.ts` 的既有投影（`Number(trimmed)`）一致：校验放过的
// 原文，下发的数字就必须是它算出来的那个值——否则 `1e3` 会被拦在表单里，却在
// 编辑表单被投成 `1000`（两套口径）。

// ── raw input strings (per-API section fields + Basic tab) ─────────
{
  assert.equal(parseTimeoutSecs("").kind, "unset", "empty stays optional")
  assert.equal(parseTimeoutSecs("   ").kind, "unset", "whitespace only is still unset")
  assert.deepEqual(parseTimeoutSecs("30"), { kind: "set", value: 30 })
  assert.deepEqual(
    parseTimeoutSecs(" 30 "),
    { kind: "set", value: 30 },
    "surrounding blanks are trimmed",
  )

  // 合法写法：投影结果就是那个正整数。
  assert.deepEqual(parseTimeoutSecs("1e3"), { kind: "set", value: 1000 }, "exponent form is exact")
  assert.deepEqual(parseTimeoutSecs("0x10"), { kind: "set", value: 16 }, "hex projects exactly too")
  assert.deepEqual(
    parseTimeoutSecs("9007199254740991"),
    { kind: "set", value: Number.MAX_SAFE_INTEGER },
    "0x1f_ffff_ffff_ffff is still exact",
  )

  // 畸形 / 半截 / 越界：一律拒绝，且绝不下发。
  for (const raw of [
    "0",
    "1.5",
    "-1",
    "1e",
    "1e-",
    "30s",
    "--1",
    "Infinity",
    "NaN",
    "9007199254740993",
  ]) {
    assert.equal(parseTimeoutSecs(raw).kind, "invalid", `${raw} must be rejected`)
  }
}

// ── numeric input (kept for callers that already hold a number) ────
{
  assert.equal(parseTimeoutSecs(undefined).kind, "unset")
  assert.deepEqual(parseTimeoutSecs(30), { kind: "set", value: 30 })
  for (const value of [0, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, 2 ** 53]) {
    assert.equal(parseTimeoutSecs(value).kind, "invalid", `${value} must be rejected`)
  }
}

// ── helpers ────────────────────────────────────────────────────────
{
  assert.equal(isValidTimeoutSecs(""), true, "unset is valid")
  assert.equal(isValidTimeoutSecs("30"), true)
  assert.equal(isValidTimeoutSecs("1e3"), true)
  assert.equal(isValidTimeoutSecs("1e"), false)
  assert.equal(isValidTimeoutSecs("1.5"), false)
  assert.equal(isValidTimeoutSecs(-1), false)

  assert.equal(timeoutSecsValue("30"), 30)
  assert.equal(timeoutSecsValue("1e3"), 1000, "the validated projection is what gets sent")
  assert.equal(timeoutSecsValue(""), undefined)
  assert.equal(
    timeoutSecsValue("1e"),
    undefined,
    "out-of-contract raw text never reaches the payload",
  )
  assert.equal(timeoutSecsValue("1.5"), undefined)
  assert.equal(timeoutSecsValue(-1), undefined)
}

console.log("provider-timeout.test: all assertions passed")
