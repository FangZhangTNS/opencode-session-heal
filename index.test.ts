import { describe, expect, mock, test } from "bun:test"

mock.module("@opencode/plugin", () => ({
  Plugin: {
    define: <T>(def: T) => def,
  },
}))

const {
  computePendingEntry,
  healPending,
  isPython3Version,
  isValidSessionId,
  matchErrorMarker,
  parseHealOutput,
} = await import("./index")

describe("session-heal TS helpers", () => {
  test("isValidSessionId accepts standard ses_ ids and rejects malformed/newline/traversal ids", () => {
    expect(isValidSessionId("ses_abc123_-XYZ")).toBe(true)
    expect(isValidSessionId("ses_abc\n")).toBe(false)
    expect(isValidSessionId(".")).toBe(false)
    expect(isValidSessionId("../evil")).toBe(false)
    expect(isValidSessionId("")).toBe(false)
    expect(isValidSessionId(null)).toBe(false)
  })
  test("matchErrorMarker finds markers deeply nested in error objects", () => {
    expect(matchErrorMarker({ data: { error: { message: "reasoning encrypted_content was rejected" } } })).toBe(
      "encrypted_content",
    )
    expect(matchErrorMarker("400 not issued to this caller")).toBe("not issued to this caller")
    expect(matchErrorMarker({ code: "invalid_encrypted_content" })).toBe("invalid_encrypted_content")
    expect(matchErrorMarker({ message: "429 rate limit exceeded" })).toBeNull()
  })

  test("isPython3Version validates Python 3 output strictly", () => {
    expect(isPython3Version("Python 3.11.9\n")).toBe(true)
    expect(isPython3Version("Python 2.7.18\n")).toBe(false)
    expect(isPython3Version("Python was not found")).toBe(false)
  })

  test("parseHealOutput sums removed + v2_removed + part_removed and checks verify=yes", () => {
    const okLine =
      "OK session=ses_1 target=1 removed=1 left=0 v2_target=2 v2_removed=2 left_v2=0 part_target=3 part_removed=3 left_part=0 keep_text=5 verify=yes"
    const parsed = parseHealOutput(okLine)
    expect(parsed).toEqual({
      ok: true,
      verified: true,
      removed: 1,
      v2Removed: 2,
      partRemoved: 3,
      totalRemoved: 6,
    })

    const unverified = parseHealOutput("OK session=ses_1 removed=1 v2_removed=0 part_removed=0 verify=no")
    expect(unverified.ok).toBe(true)
    expect(unverified.verified).toBe(false)
  })

  test("computePendingEntry preserves cutAt/markedAt for pending, refreshes both for previously healed", () => {
    const first = computePendingEntry(undefined, "encrypted_content", 1000)
    expect(first.state).toBe("pending")
    expect(first.cutAt).toBe(1000)
    expect(first.markedAt).toBe(new Date(1000).toISOString())

    // Repeated error while still pending keeps original cutAt & markedAt
    const second = computePendingEntry(first, "invalid_encrypted_content", 2000)
    expect(second.cutAt).toBe(1000)
    expect(second.markedAt).toBe(first.markedAt)

    // Re-error after being healed must generate a fresh cutAt AND fresh markedAt
    const healed = { ...first, state: "healed" as const, healedAt: new Date(3000).toISOString(), removed: 2 }
    const rePending = computePendingEntry(healed, "not issued to this caller", 9000)
    expect(rePending.state).toBe("pending")
    expect(rePending.cutAt).toBe(9000)
    expect(rePending.markedAt).toBe(new Date(9000).toISOString())
    expect(rePending.healedAt).toBeNull()
  })

  test("healPending requires verify=yes to transition to healed and deduplicates concurrent runs", async () => {
    let stored: Record<string, unknown> = {
      ses_ok: { state: "pending", cutAt: 1000, markedAt: "2026-01-01T00:00:00Z", healedAt: null },
      ses_unverified: { state: "pending", cutAt: 2000, markedAt: "2026-01-01T00:00:00Z", healedAt: null },
    }
    const storage = {
      async get() {
        await new Promise((r) => setTimeout(r, 15))
        return structuredClone(stored)
      },
      async set(_k: string, v: unknown) {
        stored = v as Record<string, unknown>
      },
    }

    let invocations = 0
    const deps = {
      resolvePythonFn: () => ({ cmd: "python", prefix: [] }),
      runFix: (_py: unknown, _script: string, sessionID: string) => {
        invocations++
        if (sessionID === "ses_ok") {
          return {
            status: 0,
            stdout: "OK session=ses_ok removed=1 v2_removed=2 part_removed=4 verify=yes",
            stderr: "",
          }
        }
        return {
          status: 0,
          stdout: "OK session=ses_unverified removed=1 v2_removed=0 part_removed=0 verify=no",
          stderr: "",
        }
      },
    }

    // Two concurrent healPending calls (simulating V2 multi-instance startup) should only run once
    await Promise.all([healPending({ storage }, deps), healPending({ storage }, deps)])
    expect(invocations).toBe(2) // once per pending session, NOT 4

    const okEntry = stored["ses_ok"] as { state: string; removed?: number }
    const unvEntry = stored["ses_unverified"] as { state: string }
    expect(okEntry.state).toBe("healed")
    expect(okEntry.removed).toBe(7)
    expect(unvEntry.state).toBe("pending")
  })
})
