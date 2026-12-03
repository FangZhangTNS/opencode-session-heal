import { Plugin } from "@opencode/plugin"

import { spawnSync } from "node:child_process"
import { existsSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

// One-shot healing for sessions that carry encrypted reasoning items issued to
// a different caller.
//
// Background: opencode replays reasoning parts holding encrypted OpenAI
// continuation state as encrypted reasoning items. Those items are bound to the
// caller that created them, so after an API key change the upstream rejects the
// replay:
//
//   reasoning `encrypted_content` was not issued to this caller
//
// Workflow (half-automatic on purpose: swapping a key is a human decision):
//   1. detect the error, mark the session pending, log, stop
//   2. the user switches the key and restarts opencode
//   3. on startup, pending sessions are healed once: the encrypted continuation
//      fields are dropped across part / session_message / session_part,
//      reasoning text is kept
//   4. a healed session is never processed again, new encrypted items keep working
//
// The plugin writes no files. State lives in plugin storage; the sqlite edit is
// done by scripts/session-heal-fix.py, which writes a row-level undo file first.

const HERE = dirname(fileURLToPath(import.meta.url))
const FIX_SCRIPT = join(HERE, "scripts", "session-heal-fix.py")
const STATE_KEY = "sessions"

export const MARKERS = ["invalid_encrypted_content", "not issued to this caller", "encrypted_content"]
export const SINGLEFLIGHT_KEY = Symbol.for("opencode.session-heal.inFlight")
export const SESSION_ID_RE = /^ses_[A-Za-z0-9_-]+$/

export function isValidSessionId(value: unknown): value is string {
  return typeof value === "string" && SESSION_ID_RE.test(value)
}

export interface HealEntry {
  state: "pending" | "healed"
  cutAt: number
  markedAt: string
  healedAt: string | null
  error?: string
  removed?: number
}

export type HealState = Record<string, HealEntry>

export interface Python {
  cmd: string
  prefix: string[]
}

export interface StorageLike {
  get(key: string): Promise<unknown>
  set(key: string, value: unknown): Promise<void>
}

export interface ParsedHealOutput {
  ok: boolean
  verified: boolean
  removed: number
  v2Removed: number
  partRemoved: number
  totalRemoved: number
}

export function isPython3Version(output: string): boolean {
  return output.trim().startsWith("Python 3.")
}

// Interpreters are probed at runtime: an absolute python path is machine
// specific and must never be shipped. SESSION_HEAL_PYTHON wins when set.
export function resolvePython(): Python | null {
  const candidates: Python[] = []
  const override = process.env.SESSION_HEAL_PYTHON
  if (override) candidates.push({ cmd: override, prefix: [] })
  candidates.push(
    { cmd: "python3", prefix: [] },
    { cmd: "python", prefix: [] },
    { cmd: "py", prefix: ["-3"] },
  )
  for (const candidate of candidates) {
    const probe = spawnSync(candidate.cmd, [...candidate.prefix, "--version"], {
      encoding: "utf8",
      timeout: 5000,
    })
    const versionOut = `${probe.stdout ?? ""}${probe.stderr ?? ""}`
    if (probe.status === 0 && isPython3Version(versionOut)) return candidate
  }
  return null
}

// Reads message/name/stack/code/... defensively: V2 error envelopes differ per
// event type, and the marker may sit several levels deep.
export function collectErrorText(error: unknown, depth = 0, seen = new Set<unknown>()): string {
  if (error == null || depth > 6) return ""
  if (typeof error === "string") return error
  if (typeof error !== "object") return String(error)
  if (seen.has(error)) return ""
  seen.add(error)
  const e = error as Record<string, unknown>
  const parts: string[] = []
  for (const k of ["message", "name", "stack", "code", "type", "statusCode", "responseBody", "error", "cause", "data"]) {
    if (e[k] !== undefined && e[k] !== null) parts.push(collectErrorText(e[k], depth + 1, seen))
  }
  if (parts.join(" ").trim().length < 20) {
    try {
      const j = JSON.stringify(error)
      if (j && j.length > 2 && j !== "{}") parts.push(j)
    } catch {}
  }
  return parts.join(" ")
}

export function matchErrorMarker(error: unknown): string | null {
  const text = collectErrorText(error).toLowerCase()
  const hit = MARKERS.find((marker) => text.includes(marker.toLowerCase()))
  return hit ?? null
}

export function parseHealOutput(out: string): ParsedHealOutput {
  const trimmed = out.trim()
  const ok = trimmed.startsWith("OK")
  const verified = /\bverify=yes\b/.test(trimmed)
  const readCount = (name: string): number => {
    const m = trimmed.match(new RegExp(`\\b${name}=(\\d+)\\b`))
    return m ? Number(m[1]) : 0
  }
  const removed = readCount("removed")
  const v2Removed = readCount("v2_removed")
  const partRemoved = readCount("part_removed")
  return {
    ok,
    verified,
    removed,
    v2Removed,
    partRemoved,
    totalRemoved: removed + v2Removed + partRemoved,
  }
}

export function computePendingEntry(
  prev: HealEntry | undefined,
  hit: string,
  nowMs: number = Date.now(),
): HealEntry {
  const keepPending = prev?.state === "pending"
  const cutAt = keepPending && typeof prev.cutAt === "number" ? prev.cutAt : nowMs
  const markedAt =
    keepPending && typeof prev.markedAt === "string" && prev.markedAt.length > 0
      ? prev.markedAt
      : new Date(nowMs).toISOString()
  return {
    state: "pending",
    cutAt,
    markedAt,
    healedAt: null,
    error: hit,
  }
}

async function loadState(ctx: { storage: Pick<StorageLike, "get"> }): Promise<HealState> {
  const raw = await ctx.storage.get(STATE_KEY)
  if (raw && typeof raw === "object") return raw as HealState
  return {}
}

async function saveState(ctx: { storage: Pick<StorageLike, "set"> }, state: HealState): Promise<void> {
  await ctx.storage.set(STATE_KEY, state)
}

export interface HealRunnerDeps {
  scriptPath?: string
  resolvePythonFn?: () => Python | null
  runFix?: (
    python: Python,
    scriptPath: string,
    sessionID: string,
    cutAt: number,
  ) => { status: number | null; stdout: string; stderr: string }
}

function defaultRunFix(
  python: Python,
  scriptPath: string,
  sessionID: string,
  cutAt: number,
): { status: number | null; stdout: string; stderr: string } {
  const result = spawnSync(
    python.cmd,
    [...python.prefix, scriptPath, "--session", sessionID, "--cut-at", String(cutAt)],
    { encoding: "utf8", timeout: 120000 },
  )
  return {
    status: result.status,
    stdout: result.stdout ?? "",
    stderr: result.stderr ?? "",
  }
}

async function runHealPending(
  ctx: { storage: StorageLike },
  deps: HealRunnerDeps = {},
): Promise<void> {
  const scriptPath = deps.scriptPath ?? FIX_SCRIPT
  const resolvePy = deps.resolvePythonFn ?? resolvePython
  const runFix = deps.runFix ?? defaultRunFix

  const state = await loadState(ctx)
  const pending = Object.entries(state).filter(
    ([sid, v]) => isValidSessionId(sid) && v?.state === "pending",
  )
  if (pending.length === 0) {
    console.info("[session-heal] no pending sessions.")
    return
  }
  if (!existsSync(scriptPath)) {
    console.error(`[session-heal] fix script missing: ${scriptPath}`)
    return
  }
  const python = resolvePy()
  if (!python) {
    console.error(
      "[session-heal] no Python 3 interpreter found. Set SESSION_HEAL_PYTHON to its path. " +
        `${pending.length} session(s) stay pending.`,
    )
    return
  }
  console.info(`[session-heal] healing ${pending.length} pending session(s).`)

  let changed = false
  for (const [sessionID, entry] of pending) {
    const result = runFix(python, scriptPath, sessionID, entry.cutAt)
    const out = `${result.stdout}${result.stderr}`.trim().replace(/\s+/g, " ").slice(0, 600)
    const parsed = parseHealOutput(out)
    if (result.status === 0 && parsed.ok && parsed.verified) {
      entry.state = "healed"
      entry.healedAt = new Date().toISOString()
      entry.removed = parsed.totalRemoved
      changed = true
      console.info(`[session-heal] healed ${sessionID} (totalRemoved=${parsed.totalRemoved}): ${out}`)
    } else {
      console.error(
        `[session-heal] heal failed or unverified session=${sessionID} status=${result.status} verified=${parsed.verified} out=${out}`,
      )
    }
  }
  if (changed) await saveState(ctx, state)
}

// Runs once per startup across all loaded plugin instances in the same process
// (singleflight prevents V2 multi-instance concurrent healPending races).
export async function healPending(
  ctx: { storage: StorageLike },
  deps: HealRunnerDeps = {},
): Promise<void> {
  const g = globalThis as Record<symbol, Promise<void> | undefined>
  if (g[SINGLEFLIGHT_KEY]) {
    await g[SINGLEFLIGHT_KEY]
    return
  }
  const task = runHealPending(ctx, deps).finally(() => {
    if (g[SINGLEFLIGHT_KEY] === task) delete g[SINGLEFLIGHT_KEY]
  })
  g[SINGLEFLIGHT_KEY] = task
  await task
}

export default Plugin.define({
  id: "session-heal",
  async setup(ctx) {
    try {
      await healPending(ctx)
    } catch (error) {
      console.error(`[session-heal] heal on startup failed: ${String(error).slice(0, 300)}`)
    }

    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          try {
            // V2 event envelope: { id, created, type, durable, location, data }.
            // These upstream 400s surface as session.step.failed /
            // session.execution.failed rather than session.error, so filter on
            // any error-shaped type and let MARKERS decide.
            const ev = event as {
              type?: string
              data?: Record<string, unknown>
              properties?: Record<string, unknown>
              durable?: { aggregateID?: string }
            }
            const type = typeof ev?.type === "string" ? ev.type : ""
            if (!/(error|failed)/i.test(type)) continue

            const props = (ev.data ?? ev.properties ?? {}) as Record<string, unknown>
            const sessionID =
              (typeof props["sessionID"] === "string" ? props["sessionID"] : "") ||
              (typeof props["sessionId"] === "string" ? props["sessionId"] : "") ||
              (typeof ev.durable?.aggregateID === "string" ? ev.durable.aggregateID : "")
            if (!isValidSessionId(sessionID)) continue

            const hit = matchErrorMarker(props["error"] ?? props)
            if (!hit) continue

            const state = await loadState(ctx)
            const next = computePendingEntry(state[sessionID], hit)
            state[sessionID] = next
            await saveState(ctx, state)
            console.error(
              `[session-heal] marked session=${sessionID} event=${type} hit=${hit} cutAt=${next.cutAt}. ` +
                "Switch the API key and restart opencode; the heal runs once on the next start.",
            )
          } catch (error) {
            console.error(`[session-heal] event handler failed: ${String(error).slice(0, 300)}`)
          }
        }
      } catch {}
    })()

    return () => controller.abort()
  },
})
