/**
 * What this session's subagents would have cost on the main session's model:
 * their own token counts, priced at Claude's published rates.
 */
import type { EngineInterface } from 'claude-code'

type Tokens = { input: number; output: number; cacheRead: number; cacheWrite: number }

// US dollars per million tokens, standard speed; cache writes are the 5-minute
// rate. Claude Code offers plugins no price lookup, so update this table from
// https://platform.claude.com/docs/en/about-claude/pricing (copied 2026-12-28).
const PRICES: Record<string, Tokens> = {
  'claude-fable-5-2': { input: 8, output: 40, cacheRead: 0.2, cacheWrite: 10 },
  'claude-mythos-5-2': { input: 8, output: 40, cacheRead: 0.2, cacheWrite: 10 },
  'claude-fable-5-1': { input: 10, output: 50, cacheRead: 0.25, cacheWrite: 12.5 },
  'claude-mythos-5-1': { input: 10, output: 50, cacheRead: 0.25, cacheWrite: 12.5 },
  'claude-fable-5': { input: 10, output: 50, cacheRead: 1, cacheWrite: 12.5 },
  'claude-mythos-5': { input: 10, output: 50, cacheRead: 1, cacheWrite: 12.5 },
  'claude-opus-5-6': { input: 4, output: 20, cacheRead: 0.2, cacheWrite: 5 },
  'claude-opus-5-5': { input: 4, output: 20, cacheRead: 0.2, cacheWrite: 5 },
  'claude-opus-5': { input: 5, output: 25, cacheRead: 0.5, cacheWrite: 6.25 },
  'claude-opus-4-8': { input: 5, output: 25, cacheRead: 0.5, cacheWrite: 6.25 },
  'claude-opus-4-7': { input: 5, output: 25, cacheRead: 0.5, cacheWrite: 6.25 },
  'claude-opus-4-6': { input: 5, output: 25, cacheRead: 0.5, cacheWrite: 6.25 },
  'claude-opus-4-5': { input: 5, output: 25, cacheRead: 0.5, cacheWrite: 6.25 },
  'claude-opus-4-1': { input: 15, output: 75, cacheRead: 1.5, cacheWrite: 18.75 },
  'claude-opus-4': { input: 15, output: 75, cacheRead: 1.5, cacheWrite: 18.75 },
  'claude-sonnet-5-6': { input: 2, output: 10, cacheRead: 0.1, cacheWrite: 2.5 },
  'claude-sonnet-5-5': { input: 2, output: 10, cacheRead: 0.1, cacheWrite: 2.5 },
  'claude-sonnet-5': { input: 2, output: 10, cacheRead: 0.2, cacheWrite: 2.5 },
  'claude-sonnet-4-6': { input: 3, output: 15, cacheRead: 0.3, cacheWrite: 3.75 },
  'claude-sonnet-4-5': { input: 3, output: 15, cacheRead: 0.3, cacheWrite: 3.75 },
  'claude-sonnet-4': { input: 3, output: 15, cacheRead: 0.3, cacheWrite: 3.75 },
  'claude-haiku-5-5': { input: 0.1, output: 0.5, cacheRead: 0.01, cacheWrite: 0.125 },
  'claude-haiku-4-5': { input: 1, output: 5, cacheRead: 0.1, cacheWrite: 1.25 },
}
// Models that charge more for a request whose whole prompt passes a length.
const LONG_PROMPT: Record<string, { over: number; prices: Tokens }> = {
  'claude-haiku-5-5': {
    over: 100_000, prices: { input: 0.5, output: 2.5, cacheRead: 0.05, cacheWrite: 0.625 },
  },
}

/** The table's name for a native model id, without its date or variant. */
function pricedName(model: string): string {
  return /claude-[a-z]+-\d+(-\d{1,2})?(?!\d)/.exec(model)?.[0] ?? ''
}

/** Dollars for one request, or undefined for a model the table lacks. */
export function price(model: string, used: Tokens): number | undefined {
  const name = pricedName(model)
  const long = LONG_PROMPT[name]
  const isLong = long && used.input + used.cacheRead + used.cacheWrite > long.over
  const rates = isLong ? long.prices : PRICES[name]
  return rates && (used.input * rates.input + used.output * rates.output
    + used.cacheRead * rates.cacheRead + used.cacheWrite * rates.cacheWrite) / 1_000_000
}

// -- token counts ------------------------------------------------------------

const PIECE = 2 * 1024 * 1024 // one engine read answers at most 4 MiB

/** The saved Pi transcripts of *ids*, named `<time>_<id>.jsonl`, either in the
 * session folder or in its one level of per-project folders. */
async function transcripts($: EngineInterface, ids: readonly string[]): Promise<{ path: string; size: number }[]> {
  const home = (await $.env.get('PI_CODING_AGENT_DIR')) ?? `${await $.env.get('HOME')}/.pi/agent`
  const root = (await $.env.get('PI_CODING_AGENT_SESSION_DIR')) ?? `${home}/sessions`
  const wanted = new Set(ids)
  const within = async (folder: string) =>
    (await $.fs.list(folder).catch(() => [])).map(entry => ({ ...entry, path: `${folder}/${entry.name}` }))
  const top = await within(root)
  const nested = await Promise.all(top.filter(({ kind }) => kind === 'dir').map(({ path }) => within(path)))
  return [...top, ...nested.flat()].filter(({ name }) =>
    name.endsWith('.jsonl') && wanted.has(name.slice(name.indexOf('_') + 1, -'.jsonl'.length)))
}

/** Every request's tokens in one transcript; one still being written can end
 * mid-line, and one that cannot be read has none. */
async function requests($: EngineInterface, { path, size }: { path: string; size: number }): Promise<Tokens[]> {
  let text = ''
  try {
    for (let offset = 0; offset < size; offset += PIECE) text += await $.fs.read(path, { offset, length: PIECE })
  } catch {
    return []
  }
  return text.split('\n').flatMap(line => {
    try {
      const usage = (JSON.parse(line) as { message?: { usage?: Partial<Tokens> } }).message?.usage
      if (!usage) return []
      const { input = 0, output = 0, cacheRead = 0, cacheWrite = 0 } = usage
      return [{ input, output, cacheRead, cacheWrite }]
    } catch {
      return []
    }
  })
}

function compact(count: number): string {
  for (const [divisor, suffix] of [[1_000_000, 'M'], [1_000, 'k']] as const) {
    if (count >= divisor) {
      const scaled = count / divisor
      return `${scaled.toFixed(scaled < 10 ? 1 : 0).replace(/\.0$/, '')}${suffix}`
    }
  }
  return String(count)
}

/** `↑input ↓output CH<cache hit>% -$<saved>` for the subagent sessions *ids*,
 * read fresh each time. A model without a known price shows no dollars. */
export async function usageText($: EngineInterface, ids: readonly string[]): Promise<string> {
  const files = ids.length ? await transcripts($, ids) : []
  const all = (await Promise.all(files.map(file => requests($, file)))).flat()
  const sum = (field: keyof Tokens) => all.reduce((total, used) => total + used[field], 0)
  const cached = sum('cacheRead') + sum('cacheWrite')
  const parts = [
    `↑${compact(sum('input'))}`,
    `↓${compact(sum('output'))}`,
    `CH${cached ? Math.round((sum('cacheRead') / cached) * 100) : 0}%`,
  ]
  const model = await $.session.model()
  if (PRICES[pricedName(model)]) {
    parts.push(`-$${all.reduce((total, used) => total + price(model, used)!, 0).toFixed(3)}`)
  }
  return parts.join(' ')
}
