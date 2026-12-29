/**
 * Orchestra's Claude Code host adapter: a thin translator between Claude Code
 * and one core session process (`python -m orchestra __session`, JSON lines
 * over stdio; the wire contract is in src/orchestra/session.py).
 *
 * Core owns every Orchestra decision and all generic wording. This module owns
 * the native side: tools, `/orch`, system-prompt placement, parent-context
 * capture, report submission, the status line, and the facts core asks for
 * (whether Claude Code is idle, compacting, or on a new session).
 */
import type { EngineInterface, Register, SessionMessage } from 'claude-code'
import { usageText } from './usage.ts'

const NOT_CONNECTED = 'orchestra is not connected to its core session for this native session.'

// The section describing the environment. Every default prompt has exactly one:
// "static" where the host moves per-machine details out of the system prompt.
const SECTION = /^env_info_(simple|static)$/
const TOOLS = /^mcp__orchestra__orch_(dispatch|status)$/

type Fields = Record<string, string>
type StatusTool = { description: string; params: Fields }
type ToolInfo = {
  dispatch: { description: string; params: Fields }
  command: { description: string; subcommands: string[] }
}
type Result = { text?: string; mode?: string; instructions?: string; tools?: { actions: string[]; status: StatusTool } }
type Frame = {
  kind: string
  id: string
  operation: string
  arguments: { text: string }
  result?: Result
  error?: string
  mode?: string
  running_roles?: Record<string, number>
  native_session_ids?: string[]
}
type Child = Awaited<ReturnType<EngineInterface['process']['open']>>['token']

/** One core process, bound for its whole life to one native session. */
type Connection = {
  session: string
  token: Child
  pending: Map<string, { resolve: (result: Result) => void; reject: (error: Error) => void }>
  sequence: number
  closed: boolean
  exited: Promise<void>
}

let root = ''
let info: ToolInfo | undefined
let started: Promise<void> | undefined
let attaching: Promise<void> | undefined
let connection: Connection | undefined
/** The native session whose `/orch off` completed; its core has shut down. */
let offSession = ''
let toolsOffered = false
let statusToolRegistered = false
let sectionAsked = false
let sectionMissingReported = false
/** Counts status changes, so a slow one never draws over a later one. */
let statusChanges = 0

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

// -- core process ------------------------------------------------------------

// Claude Code kills every descendant of a process it holds when it quits or
// reloads plugins, before any hook hears of it. Dispatched work descends from
// core and must outlive both, so what Claude Code holds is this pipe: core runs
// detached behind it and still exits by itself once its input ends.
const DETACHED = ['/bin/sh', '-c', '( "$@" <&3 3<&- & ) 3<&0 | cat', 'orchestra']

/** Exactly this checkout's code; configuration is the ambient one if set. */
async function coreEnvironment($: EngineInterface): Promise<Record<string, string>> {
  return {
    PYTHONPATH: `${root}/src`,
    ORCHESTRA_CONFIG: (await $.env.get('ORCHESTRA_CONFIG')) ?? root,
  }
}

function python(): string {
  return `${root}/.venv/bin/python`
}

async function send($: EngineInterface, to: Connection, frame: Record<string, unknown>): Promise<void> {
  if (to.closed) throw new Error(NOT_CONNECTED)
  await $.process.send({ token: to.token, text: `${JSON.stringify(frame)}\n` })
}

async function request(
  $: EngineInterface, to: Connection, operation: string, args: Record<string, unknown> = {},
): Promise<Result> {
  const id = `req-${++to.sequence}`
  const reply = new Promise<Result>((resolve, reject) => to.pending.set(id, { resolve, reject }))
  try {
    await send($, to, { kind: 'request', id, operation, arguments: args })
  } catch (error) {
    to.pending.get(id)?.reject(error as Error)
  }
  return reply
}

/** Tell core a native fact, on the connection of the session it is about. */
async function hostEvent($: EngineInterface, event: string): Promise<void> {
  const to = connection
  if (!to || to.closed) return
  await send($, to, { kind: 'host_event', event, details: {} }).catch(error =>
    $.ui.log(`Orchestra: ${message(error)}`))
}

function settle(from: Connection, frame: Frame): void {
  const waiting = from.pending.get(frame.id)
  from.pending.delete(frame.id)
  if (typeof frame.error === 'string') waiting?.reject(new Error(frame.error))
  else if (frame.result) waiting?.resolve(frame.result)
  else waiting?.reject(new Error('orchestra core sent a malformed reply.'))
}

function retire(which: Connection): void {
  which.closed = true
  for (const { reject } of which.pending.values()) reject(new Error('orchestra core session closed.'))
  which.pending.clear()
}

function receive($: EngineInterface, from: Connection, line: string): void {
  const frame = JSON.parse(line) as Frame
  if (frame.kind === 'reply') settle(from, frame)
  else if (from !== connection) return // a replaced session's core speaks for nobody
  else if (frame.kind === 'status') {
    void showStatus($, frame).catch(error => $.ui.log(`Orchestra: ${message(error)}`))
  } else if (frame.kind === 'native_request') {
    void answer($, from, frame).catch(error => $.ui.log(`Orchestra: ${message(error)}`))
  }
}

async function pump($: EngineInterface, from: Connection): Promise<void> {
  let buffer = ''
  let errors = ''
  try {
    for (;;) {
      const piece = await $.process.read({ token: from.token })
      if ('exit' in piece) break
      if (!('text' in piece)) continue
      if (piece.stream === 'stderr') {
        errors = (errors + piece.text).slice(-2000)
        continue
      }
      const lines = (buffer + piece.text).split('\n')
      buffer = lines.pop() ?? ''
      for (const line of lines) if (line.trim()) receive($, from, line)
    }
  } catch (error) {
    errors += message(error)
  }
  // Closing a connection retires it first; anything else is core going away.
  if (from.closed) return
  retire(from)
  if (from !== connection) return
  clearStatus($)
  $.ui.log(`Orchestra core stopped; /orch on reconnects. ${errors}`.trim())
}

// -- attachment --------------------------------------------------------------

function offerTools($: EngineInterface, offered: boolean): void {
  toolsOffered = offered
  $.ui.invalidate('tool.offer')
  $.ui.invalidate('prompt.section')
}

async function registerTools($: EngineInterface, status: { actions: string[]; status: StatusTool }): Promise<void> {
  const texts = (params: Fields) =>
    Object.fromEntries(Object.entries(params).map(([name, description]) => [name, { type: 'string', description }]))
  await $.tool.register({
    name: 'orch_dispatch',
    description: info!.dispatch.description,
    isDeferred: false,
    inputSchema: { type: 'object', properties: texts(info!.dispatch.params), required: ['goal'] },
  })
  const { action, limit, ...ids } = status.status.params
  await $.tool.register({
    name: 'orch_status',
    description: status.status.description,
    isDeferred: false,
    inputSchema: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: status.actions, description: action },
        limit: { type: 'number', description: limit },
        ...texts(ids),
      },
      required: ['action'],
    },
  })
  statusToolRegistered = true
}

/** Close a connection: core exits once its input ends, and dispatched work
 * keeps running. */
async function release($: EngineInterface, which: Connection): Promise<void> {
  if (which.closed) return
  retire(which)
  await $.process.end({ token: which.token })
  await which.exited
}

/** Bind *session* to a fresh core process, replacing any earlier one. */
async function attach($: EngineInterface, session: string, mode?: 'on'): Promise<void> {
  const previous = connection
  connection = undefined
  offSession = ''
  if (previous) await release($, previous)
  const { token } = await $.process.open({
    argv: [...DETACHED, python(), '-m', 'orchestra', '__session', '--parent-session', `claude:${session}`],
    env: await coreEnvironment($),
  })
  const opened: Connection = {
    session, token, pending: new Map(), sequence: 0, closed: false, exited: Promise.resolve(),
  }
  connection = opened
  opened.exited = pump($, opened)
  await hostEvent($, 'session_start')
  const initial = await request($, opened, 'initial-mode')
  if (!statusToolRegistered) await registerTools($, initial.tools!)
  const applied = mode ? await request($, opened, 'mode', { mode }) : initial
  offerTools($, applied.mode === 'on')
}

/** The live connection of the current native session, attaching if it is new.
 * `/clear` and `/resume` replace the session without a `session.start`. */
async function current($: EngineInterface): Promise<Connection | undefined> {
  await (started ??= start($))
  if (!info) return undefined
  await attaching
  const session = await $.session.id()
  if (session !== connection?.session && session !== offSession) {
    attaching ??= attach($, session).finally(() => (attaching = undefined))
    await attaching
  }
  return connection?.closed ? undefined : connection
}

/** Load core's metadata and register the controls, once per process. */
async function start($: EngineInterface): Promise<void> {
  // An Orchestra subagent never orchestrates: only an absent, blank, or
  // nonpositive marker is an unmarked parent (src/orchestra/dispatch_guard.py).
  const marker = (await $.env.get('ORCHESTRA_DISPATCH_BUDGET'))?.trim()
  if (marker && !/^(-\d+|\+?0+)$/.test(marker)) return
  root = $.plugin.root.split('/').slice(0, -3).join('/')
  try {
    const read = await $.process.run([python(), '-m', 'orchestra', 'tool-info'], { env: await coreEnvironment($) })
    if (read.exitCode !== 0) throw new Error(read.stderr.trim() || `exit status ${read.exitCode}`)
    info = JSON.parse(read.stdout) as ToolInfo
  } catch (error) {
    $.ui.log(`Orchestra is not available: ${message(error)}\nRun ${root}/orchestra doctor in a terminal, then restart Claude Code.`)
    return
  }
  await $.command.register({
    name: 'orch',
    description: info.command.description,
    argumentHint: info.command.subcommands.join('|'),
  })
}

// -- native requests from core -----------------------------------------------

async function answer($: EngineInterface, from: Connection, frame: Frame): Promise<void> {
  let result: { accepted: boolean; data?: { text: string }; error?: string }
  try {
    if (frame.operation === 'get_parent_context') {
      result = { accepted: true, data: { text: parentContext(await $.session.messages()) } }
    } else if (frame.operation === 'deliver_report') {
      // Resolves once the report has started a turn, or says why it did not.
      const submitted = await $.prompt.submit({ text: frame.arguments.text })
      result = submitted.drop === undefined ? { accepted: true } : { accepted: false, error: submitted.drop }
    } else {
      result = { accepted: false, error: `unsupported native operation: ${frame.operation}` }
    }
  } catch (error) {
    result = { accepted: false, error: message(error) }
  }
  if (!from.closed) await send($, from, { kind: 'native_result', id: frame.id, ...result })
}

const MAX_DIGEST_COMMANDS = 25
// What Claude Code writes into a user message that nobody said.
const HOST_MARKUP = /<(system-reminder|command-[a-z]+|local-command-[a-z]+)>[\s\S]*?<\/\1>/g
const FILE_TOOLS: Fields = { Read: 'read', Edit: 'edit', Write: 'write' }

/** User/assistant conversation text, then the files touched and commands run.
 * Host markup, tool payloads, and reasoning are left out. */
export function parentContext(messages: readonly SessionMessage[]): string {
  const chat: string[] = []
  const files = new Map<string, string>()
  const commands = new Map<string, string>()
  for (const { role, text, toolUses } of messages) {
    const words = text.replace(HOST_MARKUP, '').trim()
    if (words) chat.push(`${role}: ${words}`)
    for (const { tool, input, isError } of toolUses) {
      const { file_path: path, command } = input
      if (FILE_TOOLS[tool] && typeof path === 'string' && !files.has(path)) {
        files.set(path, `  ${path} (${FILE_TOOLS[tool]})`)
      } else if (tool === 'Bash' && typeof command === 'string' && !commands.has(command)) {
        commands.set(command, `  ${command} -> ${isError ? 'failed' : 'ok'}`)
      }
    }
  }
  if (!chat.length) return ''
  const lines = [...chat, '']
  if (files.size) lines.push('Files touched:', ...files.values())
  if (commands.size) lines.push('Commands run:', ...[...commands.values()].slice(-MAX_DIGEST_COMMANDS))
  return `${lines.join('\n').trimEnd()}\n`
}

function clearStatus($: EngineInterface): void {
  statusChanges++
  $.ui.status(undefined)
}

/** Subagent usage and what it saved, mode, then each running role with one
 * capital letter per running job. */
async function showStatus($: EngineInterface, frame: Frame): Promise<void> {
  if (frame.mode !== 'on') return clearStatus($)
  const change = ++statusChanges
  const usage = await usageText($, frame.native_session_ids ?? [])
  if (change !== statusChanges) return
  const roles = Object.entries(frame.running_roles ?? {})
    .filter(([, count]) => count > 0)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([role, count]) => role.slice(0, count).toUpperCase() + role.slice(count).toLowerCase())
  $.ui.status([usage, '(Orchestra:on)', ...roles].join(' '))
}

// -- /orch -------------------------------------------------------------------

function dispatchArguments(text: string): Record<string, string> {
  const args: Record<string, string> = {}
  let goal = text.trim()
  const option = /^--(role|task-label)\s+(?:"([^"]*)"|(\S+))\s*/
  for (let found; (found = option.exec(goal)); goal = goal.slice(found[0].length)) {
    args[found[1] === 'role' ? 'role' : 'taskLabel'] = found[2] ?? found[3]!
  }
  return { goal, ...args }
}

async function turnOff($: EngineInterface, from: Connection): Promise<string> {
  offerTools($, false)
  try {
    // Core cancels this session's work and answers once its cleanup is verified.
    const { text = '' } = await request($, from, 'shutdown')
    offSession = from.session
    return text
  } finally {
    clearStatus($)
    await release($, from)
  }
}

async function command($: EngineInterface, line: string): Promise<string> {
  const [name = '', first] = line.trim().split(/\s+/)
  let to = await current($)
  if (name === 'on') {
    if (to) {
      const { mode, text = '' } = await request($, to, 'mode', { mode: 'on' })
      offerTools($, mode === 'on')
      return text
    }
    await attach($, await $.session.id(), 'on')
    return 'Orchestra: on'
  }
  if (!to) {
    if (offSession && (name === 'status' || name === 'off')) return 'Orchestra: off'
    throw new Error(offSession ? 'Orchestra is off for this session; /orch on turns it on.' : NOT_CONNECTED)
  }
  if (name === 'off') return turnOff($, to)
  let operation = name || 'help'
  let args: Record<string, unknown> = {}
  if (name === 'do') {
    operation = 'dispatch'
    args = dispatchArguments(line.trim().slice(name.length))
    if (!args.goal) throw new Error('Usage: /orch do [--role ROLE] [--task-label LABEL] <goal>')
  } else if (name === 'history' && first) {
    args = { limit: /^\d+$/.test(first) ? Number(first) : first }
  } else if (name === 'stop') {
    if (!first) throw new Error('Usage: /orch stop <run-id>')
    args = { runId: first }
  } else if (name === 'liveview') {
    // Only this user control may ask for core's default target.
    args = first ? { sessionId: first } : { defaultTarget: true }
  }
  return (await request($, to, operation, args)).text ?? ''
}

// -- hooks -------------------------------------------------------------------

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const result = await next(e)
    await current($).catch(error => $.ui.log(`Orchestra did not start: ${message(error)}`))
    return result
  })

  on('command.run', { command: 'orch' }, async ($, e) => {
    const text = await command($, e.args).catch(error => `Orchestra: ${message(error)}`)
    return { text: `${`/orch ${e.args}`.trim()}\n${text.trimEnd()}`, isTextDisplayOnly: true }
  })

  // Claude Code keeps a typed command in the conversation without its output,
  // where the model takes it for something still to do. Editing it out also
  // takes it off the screen, so the output above opens with it.
  on('session.append', { door: 'command' }, async ($, e, next) => {
    const isOrch = e.message.content.some(block =>
      block.type === 'text' && String(block.text).startsWith('<command-name>/orch</command-name>'))
    return next(isOrch ? { ...e, message: { ...e.message, content: [] } } : e)
  })

  on('prompt.autocomplete', async ($, e, next) => {
    const result = await next(e)
    if (!info || e.text.slice(0, e.start) !== '/orch ') return result
    const matching = info.command.subcommands.filter(name => name.startsWith(e.token))
    return { suggestions: [...result.suggestions, ...matching.map(text => ({ text }))] }
  })

  on('tool.run', { tool: TOOLS }, async ($, e) => {
    const input = e as unknown as Record<string, unknown>
    // Only the documented fields cross; core judges their values.
    const pick = (...names: string[]) =>
      Object.fromEntries(names.filter(name => input[name] !== undefined).map(name => [name, input[name]]))
    try {
      const to = await current($)
      if (!to || !toolsOffered) throw new Error(NOT_CONNECTED)
      const reply = e.tool.endsWith('orch_dispatch')
        ? await request($, to, 'dispatch', pick('goal', 'role', 'taskLabel', 'additionalContext'))
        : await request($, to, String(input.action ?? ''), pick('limit', 'runId', 'sessionId'))
      return { result: reply.text ?? '' }
    } catch (error) {
      return { deny: message(error) }
    }
  })

  on('tool.offer', { tool: TOOLS }, async ($, e, next) => {
    const result = await next(e)
    return { ...result, isOffered: result.isOffered && toolsOffered, breakPromptCache: true }
  })

  // Core decides the instructions; they are empty while Orchestra is off.
  // Claude Code keeps a section until told otherwise, so each prompt drops the
  // kept answer below and the next one asks again. Nothing enters the
  // conversation, and subagents compose their own prompts.
  on('prompt.section', { name: SECTION }, async ($, e, next) => {
    const section = await next(e)
    sectionAsked = true
    let text = ''
    try {
      const to = await current($)
      if (to) text = (await request($, to, 'orchestrator-instructions')).instructions ?? ''
    } catch (error) {
      $.ui.log(`Orchestra instructions were not applied: ${message(error)}`)
    }
    return {
      text: text ? [section.text, text].filter(Boolean).join('\n\n') : section.text,
      breakPromptCache: true,
    }
  })

  on('prompt.submit', async ($, e, next) => {
    const result = await next(e)
    $.ui.invalidate('prompt.section')
    return result
  })

  // Claude Code takes a submitted report only between turns, and after an
  // interrupted turn only once the user has spoken again. Core holds a ready
  // report until it hears "available".
  on('turn.start', async ($, e, next) => {
    if (!e.agentId) await hostEvent($, 'unavailable')
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (e.agentId) return result
    if (e.reason !== 'aborted') await hostEvent($, 'available')
    // A replaced system prompt has no such section, so it was never asked for.
    if (toolsOffered && !sectionAsked && !sectionMissingReported) {
      sectionMissingReported = true
      $.ui.log('Orchestra instructions were not applied: this session does not use the default system prompt.')
    }
    return result
  })

  on('session.compact', async ($, e, next) => {
    if (e.agentId || e.trigger === 'precompute') return next(e)
    await hostEvent($, 'compaction_start')
    try {
      return await next(e)
    } finally {
      await hostEvent($, 'compaction_end')
    }
  })
}
