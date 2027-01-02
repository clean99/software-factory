export const meta = {
  name: 'oss-wave',
  description: 'Run scoped factory roles with independent value and code review',
  whenToUse: 'Pass factory, concurrency, optional reserve and run, and tasks with key, role, item, repo, optional schema, lock_key and note',
  phases: [{ title: 'Prepare' }, { title: 'Review' }, { title: 'Fix' }],
}

const A = args || {}
const F = A.factory === undefined ? '$HOME/Documents/software-factory' : A.factory
const MAX = A.concurrency === undefined ? 4 : A.concurrency
// Slots exploration (scout, value review) may never take, so implementation and review start without waiting.
const RESERVE = A.reserve === undefined ? (MAX > 1 ? 1 : 0) : A.reserve
// With a run name, every stage takes the machine-wide lease (bin/factory brief --lease) shared by all waves and runs.
const RUN = A.run
const DEFER_MS = A.defer_ms === undefined ? 120000 : A.defer_ms
const MAX_DEFERRALS = A.max_deferrals === undefined ? 5 : A.max_deferrals
const MAX_DEFER_MS = A.max_defer_ms === undefined ? 600000 : A.max_defer_ms
const MAX_WAIT_MS = A.max_wait_ms === undefined ? 3600000 : A.max_wait_ms
const exploration = new Set(['scout', 'value-review'])
const roles = ['scout', 'value-review', 'implement', 'review', 'fix', 'follow', 'coordinator-review', 'takeover', 'record']
const aliases = { hunt: 'scout', finish: 'implement' }
if (typeof F !== 'string' || !F) throw new Error('args.factory must name the factory directory')
if (!Number.isInteger(MAX) || MAX < 1) throw new Error('args.concurrency must be a positive integer')
if (!Number.isInteger(RESERVE) || RESERVE < 0 || (MAX > 1 && RESERVE >= MAX) || (MAX === 1 && RESERVE > 0)) throw new Error('args.reserve must leave exploration at least one slot')
if (RUN !== undefined && (typeof RUN !== 'string' || !/^[\w.:-]+$/.test(RUN))) throw new Error('args.run must be a plain name')
if (!Number.isInteger(MAX_DEFER_MS) || MAX_DEFER_MS < DEFER_MS || MAX_DEFER_MS < 0) throw new Error('args.max_defer_ms must be an integer at least args.defer_ms')
if (!Number.isInteger(MAX_WAIT_MS) || MAX_WAIT_MS < 0) throw new Error('args.max_wait_ms must be a non-negative integer')
if (!Array.isArray(A.tasks) || !A.tasks.length) throw new Error('args.tasks must be a non-empty array')

const keys = new Set()
const tasks = A.tasks.map((task, index) => {
  const kind = task.role || task.kind
  const role = aliases[kind] || kind
  if (!roles.includes(role)) throw new Error(`Unsupported task role: ${kind}`)
  const key = task.key || `${kind}-${index + 1}`
  if (keys.has(key)) throw new Error(`Duplicate task key: ${key}`)
  keys.add(key)
  for (const field of ['item', 'repo', 'lock_key', 'note', 'prompt']) {
    if (task[field] !== undefined && typeof task[field] !== 'string') throw new Error(`Task ${key}: ${field} must be a string`)
  }
  // In-wave key: the repository's basename, so renamed aliases (facebook/lexical, meta/lexical) still serialize; this
  // over-serializes same-named repositories, the safe direction. Exclusion across waves and runs is the canonical
  // owner/repo lease taken by bin/factory brief --lease (factory/core/leases.py).
  const lockKey = (task.lock_key === undefined ? task.repo || '' : task.lock_key).split('/').pop().toLowerCase()
  return { key, role, item: task.item, repo: task.repo, schema: task.schema, lock_key: lockKey, note: task.note === undefined ? task.prompt : task.note,
           state: { gatedWait: 0, lastDeferred: null } }
})

const resultSchema = role => ({
  type: 'object',
  properties: {
    item: { type: 'string' },
    head: { type: 'string' },
    verdict: { type: 'string', enum: (role === 'scout' || role === 'value-review' ? ['build', 'propose', 'drop'] : ['ship', 'fix-needed', 'drop']).concat(['deferred']) },
    summary: { type: 'string' },
    ...(role.includes('review') ? { complete: { type: 'boolean' } } : {}),
    ...(role === 'follow' ? { reply_only: { type: 'boolean' } } : {}),
  },
  required: role.includes('review') ? ['item', 'head', 'summary', 'complete'] : ['item', 'head', 'verdict', 'summary'],
  additionalProperties: false,
})
const quote = value => "'" + String(value).replace(/'/g, "'\\''") + "'"
const factoryPrefix = F.replace(/\/+$/, '') + '/'
const defaultTail = '/Documents/software-factory/'
const normalizeItem = item => {
  if (!item) return item
  if (item.startsWith(factoryPrefix)) {
    item = item.slice(factoryPrefix.length)
  } else if (A.factory === undefined && /^(\/|~|\$HOME)/.test(item) && item.includes(defaultTail)) {
    // Without an explicit factory the script cannot expand $HOME, so the default checkout is recognised by its tail.
    item = item.slice(item.indexOf(defaultTail) + defaultTail.length)
  }
  return item.replace(/\/+$/, '')
}
// Items are compared in their normalised form, but a worker may run the command from any directory.
const itemArgument = item => {
  if (/^(\/|~|\$HOME)/.test(item)) return quote(item)
  return A.factory === undefined ? `"${factoryPrefix}"${quote(item)}` : quote(`${factoryPrefix}${item}`)
}
// Both reviews are made by the reviewer model in a session of its own; the agent here only starts it and waits. In nearly
// all of the 44 pull requests of 26 and 27 December 2026 author and reviewer were the same model.
const reviewPrompt = (task, role, item) => {
  const command = [binary, 'review', 'run', '--item', itemArgument(item)]
  if (role === 'value-review') command.push('--value')
  if (task.note) command.push('--task', quote(task.note))
  if (RUN) command.push('--lease', quote(`${RUN}:${task.key}`))
  return 'Run this command with a shell timeout of ten minutes. It has another model review the item, which can take an hour: while it prints ' +
    '"state": "running", run the same command again. Do not review, judge or edit anything yourself, and do not replace the ' +
    'reviewer when it is unavailable: the item then waits. Return only {item, head, verdict, summary, complete} from the last JSON line it printed. ' +
    `If it printed an error instead, the same command would print it again: return {item, head: '', summary: <the error>, complete: false}.\n${command.join(' ')}`
}
const binary = A.factory === undefined ? `"${factoryPrefix}bin/factory"` : quote(`${factoryPrefix}bin/factory`)
const promptFor = (task, role, item) => {
  // An item of schema 1 keeps its Markdown review, which the recorded reviewer session refuses each time.
  if (item && task.schema !== 1 && ['review', 'value-review'].includes(role)) return reviewPrompt(task, role, item)
  const command = [binary, 'brief', quote(role)]
  if (item) command.push('--item', itemArgument(item))
  if (task.repo) command.push('--repo', quote(task.repo))
  if (task.note) command.push('--task', quote(task.note))
  if (RUN) command.push('--lease', quote(`${RUN}:${task.key}`))
  let fields = 'item, head, verdict, summary'
  if (role.includes('review')) fields += ', complete'
  if (role === 'follow') fields += ', reply_only'
  const files = "The item's validation.md, verify.md, interview.md, pr.md and proposal.md are deliverables: " +
    'the coordinator asks you to edit the existing files in place. Create no other Markdown reports in the item; ' +
    'Markdown the upstream project requires in the change itself, such as a .changeset entry, is part of the code.'
  const lease = RUN ? " If the brief prints LEASE BUSY or a GitHub rate-limit pause stops the work, return verdict 'deferred': that is a wait, never a drop." : ''
  const evidence = role === 'scout' ? ' Keep raw API dumps and tree listings out of tracked paths: use a local scratch directory or the ignored runs/<date>/<shift>/artifacts/ directory. Record only the evidence you cite, with source URLs and concise excerpts, in curated item or shift records outside artifacts/.' : ''
  return `Run this command, follow the brief it prints, then return only {${fields}}. ${files}${evidence}${lease}\n${command.join(' ')}`
}

// One pool with two classes: execution stages are always served before waiting exploration, and exploration may
// hold at most MAX - RESERVE slots. Each stage takes its own slot, so a qualified item starts implementation as soon
// as a slot frees, instead of queueing behind scouts that arrived earlier.
let active = 0
let exploring = 0
const waiting = { execution: [], exploration: [] }
const admissible = cls => active < MAX && (cls === 'execution' || exploring < MAX - RESERVE)

// Machine-wide LEASE BUSY means every wave on this machine is contending for the same worker slots. One shared
// backoff per gated slot class replaces per-task retries: waiting tasks spawn no agent, one probe is released per
// window, and only a task's own probes spend its deferral count.
const GATE_TIMEOUT = Symbol('gate timeout')
const gate = { active: false, level: null, window: DEFER_MS, reason: '', probes: new Set(), probeSeq: 0, release: null }
const gatedClass = cls => gate.active && (gate.level === 'all' || cls === 'exploration')
const isGlobalDeferral = result => !!result && typeof result === 'object' && result.verdict === 'deferred' &&
  typeof result.summary === 'string' && /lease busy \(global\)/i.test(result.summary)
// The reserve refusal is the global reason whose text starts with the exploration sentence; any other global summary,
// including one that only mentions exploration later, gates every role.
const explorationOnly = summary => /^lease busy \(global\):\s*\d+ of \d+ slots are the most exploration may hold\b/i.test(summary)

function delay(ms) {
  if (!(ms > 0) || typeof setTimeout !== 'function') return { promise: Promise.resolve(), cancel() {} }
  let handle
  const promise = new Promise(resolve => { handle = setTimeout(resolve, ms) })
  return { promise, cancel() { if (typeof clearTimeout === 'function') clearTimeout(handle) } }
}
function cancelRelease() {
  if (!gate.release) return
  gate.release.cancel()
  gate.release = null
}
function gatedWaiters() {
  const result = []
  for (const cls of ['execution', 'exploration']) {
    if (!gatedClass(cls)) continue
    for (const waiter of waiting[cls]) if (!waiter.done) result.push(waiter)
  }
  return result
}
function creditGatedWaiters(waiters, ms) {
  if (!(ms > 0)) return
  for (const waiter of waiters) {
    if (!waiter.done && waiting[waiter.cls].includes(waiter)) waiter.state.gatedWait += ms
  }
}
function timeoutWaiter(waiter, reschedule = true) {
  if (waiter.done) return
  const index = waiting[waiter.cls].indexOf(waiter)
  if (index >= 0) waiting[waiter.cls].splice(index, 1)
  waiter.done = true
  if (waiter.timeout) { waiter.timeout.cancel(); waiter.timeout = null }
  if (waiter.probe) {
    const probe = waiter.probe
    gate.probes.delete(probe)
    if (probe.monitor) { probe.monitor.cancel(); probe.monitor = null }
    if (reschedule && gate.active) scheduleRelease()
  }
  waiter.state.gatedWait = MAX_WAIT_MS
  waiter.resolve('timeout')
}
function startWaiterTimer(waiter) {
  if (waiter.done || waiter.timeout) return
  const remaining = MAX_WAIT_MS - waiter.state.gatedWait
  if (remaining <= 0) { timeoutWaiter(waiter); return }
  const sleeper = delay(remaining)
  waiter.timeout = sleeper
  sleeper.promise.then(() => {
    if (!waiter.done && waiter.timeout === sleeper) timeoutWaiter(waiter)
  })
}
function timeoutGatedWaiters() {
  for (const cls of ['execution', 'exploration']) {
    if (!gatedClass(cls)) continue
    for (const waiter of [...waiting[cls]]) {
      if (!waiter.done && waiter.state.gatedWait >= MAX_WAIT_MS) timeoutWaiter(waiter, false)
    }
  }
}
function startGatedWaiterTimers() {
  for (const cls of ['execution', 'exploration']) {
    if (!gatedClass(cls)) continue
    for (const waiter of [...waiting[cls]]) if (!waiter.done) startWaiterTimer(waiter)
  }
}
function hasGatedWaiter() {
  for (const cls of ['execution', 'exploration']) {
    if (gatedClass(cls) && waiting[cls].some(waiter => !waiter.done && !waiter.probe)) return true
  }
  return false
}
function probePending() {
  for (const probe of gate.probes) if (!probe.started || probe.monitor) return true
  return false
}
function selectProbeWaiter() {
  const classes = gate.level === 'all' ? ['execution', 'exploration'] : ['exploration']
  for (const cls of classes) {
    if (!gatedClass(cls)) continue
    const queue = waiting[cls]
    let best = -1
    for (let i = 0; i < queue.length; i++) {
      const waiter = queue[i]
      if (waiter.done || waiter.probe) continue
      if (best < 0 || waiter.stage > queue[best].stage) best = i
    }
    if (best >= 0) return queue[best]
  }
  return null
}
function armProbeMonitor(probe) {
  if (!gate.active || !gate.probes.has(probe) || probe.monitor) return
  const ms = Math.max(0, gate.window)
  const waiters = gatedWaiters()
  const sleeper = delay(ms)
  probe.monitor = sleeper
  sleeper.promise.then(() => {
    if (probe.monitor !== sleeper || !gate.active || !gate.probes.has(probe)) return
    probe.monitor = null
    creditGatedWaiters(waiters, ms)
    timeoutGatedWaiters()
    if (!gate.active || !gate.probes.has(probe)) return
    // The probe is still running when its window ends: waiters that joined during that window are not credited for
    // it, the backoff restarts at DEFER_MS, and the next window releases another probe.
    gate.window = DEFER_MS
    scheduleRelease()
  })
}
function scheduleRelease() {
  if (!gate.active || gate.release || probePending() || !hasGatedWaiter()) return
  const ms = Math.max(0, gate.window)
  const waiters = gatedWaiters()
  const sleeper = delay(ms)
  gate.release = sleeper
  sleeper.promise.then(() => {
    if (gate.release !== sleeper || !gate.active) return
    gate.release = null
    creditGatedWaiters(waiters, ms)
    timeoutGatedWaiters()
    if (!gate.active) return
    releaseProbe()
  })
}
function ensureGate() {
  if (gate.active && !gate.release && !probePending() && hasGatedWaiter()) scheduleRelease()
}
function settleProbe(probe, kind) {
  if (!gate.probes.has(probe)) return
  gate.probes.delete(probe)
  if (probe.monitor) { probe.monitor.cancel(); probe.monitor = null }
  if (!gate.active) return
  if (kind === 'success') { clearContention(); return }
  if (kind === 'global') gate.window = Math.min(gate.window * 2, MAX_DEFER_MS)
  cancelRelease()
  scheduleRelease()
}
function clearContention() {
  gate.active = false
  gate.level = null
  gate.window = DEFER_MS
  gate.reason = ''
  cancelRelease()
  for (const probe of gate.probes) {
    if (probe.monitor) { probe.monitor.cancel(); probe.monitor = null }
  }
  gate.probes.clear()
  for (const cls of ['execution', 'exploration']) {
    for (const waiter of waiting[cls]) {
      if (waiter.timeout) { waiter.timeout.cancel(); waiter.timeout = null }
      waiter.probe = null
    }
  }
  wake()
}
function engageContention(level, summary) {
  if (gate.active) {
    if (level === 'all' && gate.level !== 'all') gate.level = 'all'
    if (summary) gate.reason = summary
    startGatedWaiterTimers()
    ensureGate()
    return
  }
  gate.active = true
  gate.level = level
  gate.window = DEFER_MS
  gate.reason = summary || ''
  gate.probes.clear()
  cancelRelease()
  startGatedWaiterTimers()
  scheduleRelease()
}
function observeAttempt(probe, result) {
  const global = isGlobalDeferral(result)
  if (global) engageContention(explorationOnly(result.summary) ? 'exploration' : 'all', result.summary)
  if (!probe) return
  if (global) settleProbe(probe, 'global')
  else if (result && result.verdict === 'deferred') settleProbe(probe, 'scoped')
  else settleProbe(probe, 'success')
}
function releaseProbe() {
  if (!gate.active || gate.release) return false
  const waiter = selectProbeWaiter()
  if (!waiter) return false
  const probe = { token: ++gate.probeSeq, state: waiter.state, role: waiter.role, cls: waiter.cls, started: false, monitor: null }
  waiter.probe = probe
  gate.probes.add(probe)
  wake()
  return true
}

// Within a class a later stage of a chain goes first (value review before new scouts), then arrival order.
function pickWaitable(queue, blocked) {
  let best = -1
  for (let i = 0; i < queue.length; i++) {
    const waiter = queue[i]
    if (waiter.done || (blocked && !waiter.probe)) continue
    if (best < 0 || waiter.stage > queue[best].stage) best = i
  }
  return best < 0 ? null : queue.splice(best, 1)[0]
}
function wake() {
  for (const cls of ['execution', 'exploration']) {
    while (waiting[cls].length && admissible(cls)) {
      const waiter = pickWaitable(waiting[cls], gatedClass(cls))
      if (!waiter) break
      active++
      if (cls === 'exploration') exploring++
      if (waiter.timeout) { waiter.timeout.cancel(); waiter.timeout = null }
      waiter.done = true
      waiter.resolve('admitted')
    }
  }
}
async function slot(task, role, stage, fn) {
  const cls = exploration.has(role) ? 'exploration' : 'execution'
  const state = task.state
  let waiter = null
  if (gatedClass(cls) && state.gatedWait >= MAX_WAIT_MS) return GATE_TIMEOUT
  if (!gatedClass(cls) && admissible(cls) && !waiting[cls].length) {
    active++
    if (cls === 'exploration') exploring++
  } else {
    const admission = await new Promise(resolve => {
      waiter = { stage, resolve, state, role, cls, probe: null, timeout: null, done: false }
      waiting[cls].push(waiter)
      if (gatedClass(cls)) startWaiterTimer(waiter)
      wake()
      ensureGate()
    })
    if (admission === 'timeout') return GATE_TIMEOUT
  }
  const probe = waiter ? waiter.probe : null
  if (probe) {
    probe.started = true
    armProbeMonitor(probe)
  }
  try {
    const result = await fn()
    observeAttempt(probe, result)
    return result
  } catch (error) {
    observeAttempt(probe, null)
    throw error
  } finally {
    active--
    if (cls === 'exploration') exploring--
    wake()
  }
}
const pause = ms => (ms > 0 && typeof setTimeout === 'function' ? new Promise(resolve => setTimeout(resolve, ms)) : Promise.resolve())

async function run(task, role, item, stage) {
  item = normalizeItem(item)
  const schema = resultSchema(role)
  let phaseName = 'Prepare'
  if (role.includes('review')) {
    phaseName = 'Review'
  } else if (['fix', 'follow', 'takeover'].includes(role)) {
    phaseName = 'Fix'
  }
  let deferrals = 0
  for (let attempt = 1; attempt <= 4; attempt++) {
    const label = `${task.key}:${stage}:${role}:attempt-${attempt}/4` + (deferrals ? `:deferred-${deferrals}` : '')
    const prompt = promptFor(task, role, item) + (attempt > 1 ? `\nAttempt ${attempt}/4: the previous attempt returned nothing; reuse its item artifacts.` : '')
    const opts = { label, phase: phaseName, schema }
    if (A.model) opts.model = A.model
    // When that model does not answer, the scout runs on the model of the session.
    if (role === 'scout' && A.scout_model && attempt === 1) opts.model = A.scout_model
    let result = await slot(task, role, stage, () => agent(prompt, opts))
    if (result === GATE_TIMEOUT) {
      const last = task.state.lastDeferred
      const reason = last && last.summary ? last.summary : (gate.reason || 'shared lease contention')
      return {
        item: item || (last && last.item) || '',
        head: (last && last.head) || '',
        verdict: 'deferred',
        summary: `${task.key}: ${role} still waiting after ${deferrals} deferrals: gated wait reached ${MAX_WAIT_MS}ms: ${reason}`,
        unfinished: true,
      }
    }
    if (result === null || result === undefined || result === '') {
      log(`${label}: returned nothing`)
      continue
    }
    if (typeof result !== 'object' || ['item', 'head', 'summary'].some(field => typeof result[field] !== 'string') ||
        (result.complete !== undefined && typeof result.complete !== 'boolean')) {
      throw new Error(`${label}: invalid result; correct the input or schema before retrying`)
    }
    result = { ...result, item: normalizeItem(result.item) }
    if (result.verdict === 'deferred') {
      // A lease held elsewhere, shared contention or a GitHub quota pause: wait and try the same stage again; not an
      // attempt, not a drop. Repository-scoped deferrals keep their per-task pause; machine-wide ones wait on the gate.
      log(`${label}: deferred: ${result.summary}`)
      task.state.lastDeferred = result
      if (deferrals >= MAX_DEFERRALS) {
        return { item: item || result.item || '', head: result.head || '', verdict: 'deferred', summary: `${task.key}: ${role} still waiting after ${deferrals} deferrals: ${result.summary}`, unfinished: true }
      }
      deferrals++
      attempt--
      const cls = exploration.has(role) ? 'exploration' : 'execution'
      if (!isGlobalDeferral(result) || !gatedClass(cls)) await pause(DEFER_MS)
      continue
    }
    if (item && result.item !== item) throw new Error(`${label}: returned a different item`)
    if (role.includes('review') && (result.complete !== true || !result.verdict)) {
      return { ...result, complete: false, verdict: 'incomplete', unfinished: true }
    }
    if (!schema.properties.verdict.enum.includes(result.verdict)) throw new Error(`${label}: invalid verdict; correct the result before retrying`)
    if (['build', 'propose'].includes(result.verdict) && !result.item) throw new Error(`${label}: ${result.verdict} requires an item; return the saved item path`)
    return result
  }
  let verdict = 'fix-needed'
  if (role.includes('review')) {
    verdict = 'incomplete'
  } else if (role === 'scout') {
    verdict = 'drop'
  }
  return {
    item: item || '',
    head: '',
    verdict,
    summary: `${task.key}: ${role} returned nothing after 4 attempts; inspect partial artifacts`,
    unfinished: true,
  }
}

async function execute(task) {
  let role = task.role
  let result = await run(task, role, task.item, 1)
  let stage = 2
  if (result.unfinished) return result
  if (role === 'scout') {
    if (!['build', 'propose'].includes(result.verdict)) return result
    result = await run(task, 'value-review', result.item, stage++)
    role = 'value-review'
    if (result.unfinished) return result
  }
  if (role === 'value-review') {
    if (result.verdict !== 'build') return result
    result = await run(task, 'implement', result.item, stage++)
    role = 'implement'
    if (result.unfinished) return result
  }
  if (['implement', 'fix', 'follow', 'takeover'].includes(role)) {
    if (result.verdict !== 'ship' || !result.item) return result
    // Drafted replies without a code or PR text change go straight to the coordinator, who checks and posts them.
    if (result.reply_only === true) return result
    result = await run(task, 'review', result.item, stage++)
    if (result.unfinished) return result
  }
  if (['implement', 'review'].includes(role) && result.complete === true && result.verdict === 'fix-needed' && result.item) {
    result = await run(task, 'fix', result.item, stage++)
    if (result.verdict === 'ship') result = await run(task, 'review', result.item, stage++)
  }
  return result
}

// Missing repository identity serializes the wave, including legacy notes-only tasks.
const serializeAll = tasks.some(task => !task.lock_key)
const queues = new Map()
// The lease has one owner from the first stage to the end: when each stage gave it back, another session took the checkout
// between the value review and the implementation (2026-12-27). If this fails, it ends with the session or its time.
async function endLease(task) {
  if (!RUN) return
  const command = `${binary} lease release --holder ${quote(`${RUN}:${task.key}`)}`
  try {
    await agent(`Run this one command, do nothing else and return its output.\n${command}`, { label: `${task.key}:end:release`, phase: 'Fix' })
  } catch (error) { log(`${task.key}: ${command} failed: ${error.message}`) }
}
async function inRepo(task) {
  const key = serializeAll ? '*' : task.lock_key
  const previous = queues.get(key) || Promise.resolve()
  let release
  const current = new Promise(resolve => { release = resolve })
  queues.set(key, current)
  await previous
  try {
    const { item, head, verdict, summary } = await execute(task)
    return { item, head, verdict, summary }
  } finally {
    await endLease(task)
    release()
  }
}

try {
  return await parallel(tasks.map(task => () => inRepo(task)))
} finally {
  cancelRelease()
  for (const cls of ['execution', 'exploration']) {
    for (const waiter of waiting[cls]) {
      if (waiter.timeout) { waiter.timeout.cancel(); waiter.timeout = null }
      waiter.done = true
    }
  }
  for (const probe of gate.probes) {
    if (probe.monitor) { probe.monitor.cancel(); probe.monitor = null }
  }
  gate.probes.clear()
  gate.active = false
}
