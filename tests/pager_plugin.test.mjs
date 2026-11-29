import assert from "node:assert/strict"
import { randomUUID } from "node:crypto"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"

test("a queued SSE page wakes the project's idle session before it is acknowledged", { timeout: 3000 }, async (t) => {
  const directory = mkdtempSync(join(tmpdir(), "pager-plugin-"))
  t.after(() => rmSync(directory, { recursive: true, force: true }))
  const token = randomUUID()
  const page = { id: randomUUID(), JOB_ID: "test-release", status: "success" }
  const sessionFile = join(directory, ".pager_session")
  writeFileSync(sessionFile, token, { mode: 0o600 })
  Object.assign(process.env, { PAGER_URL: "http://relay.invalid", PAGER_SESSION_FILE: sessionFile, PAGER_SESSION_ID: "", PAGER_TRANSPORT: "sse" })

  const steps = []
  const prompts = []
  let onAck
  const acked = new Promise(resolve => { onAck = resolve })
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === `http://relay.invalid/mailboxes/${token}/events`) {
      steps.push("subscribe")
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(`event: page\ndata: ${JSON.stringify(page)}\n\n`))
      } }))
    }
    if (url === `http://relay.invalid/mailboxes/${token}/ack` && options.method === "POST") {
      steps.push("ack")
      onAck(JSON.parse(options.body))
      return Response.json({ acked: true })
    }
    throw new Error("unexpected relay request")
  })
  const client = {
    app: { log: async () => {} },
    session: {
      list: async () => ({ data: [
        { id: "other-project", directory: tmpdir(), time: { updated: 3 } },
        { id: "child", directory, parentID: "idle-session", time: { updated: 2 } },
        { id: "idle-session", directory, time: { updated: 1 } },
      ] }),
      promptAsync: async request => { steps.push("prompt"); prompts.push(request); return { data: undefined } },
    },
  }

  const { PagerPlugin } = await import("../plugins/pager.js")
  const hooks = await PagerPlugin({ directory, client })
  const output = { system: [] }
  await hooks["experimental.chat.system.transform"]({}, output)
  assert.match(output.system.join("\n"), /--fork/)
  assert.deepEqual(await acked, { id: page.id })
  assert.deepEqual(steps, ["subscribe", "prompt", "ack"])
  assert.equal(prompts[0].path.id, "idle-session")
  assert.match(prompts[0].body.parts[0].text, /Pagerbericht ontvangen:[\s\S]*test-release/)
})
