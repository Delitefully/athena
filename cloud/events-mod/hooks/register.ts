// The reader's half inside Claude Code. athena/caps/_cloudevents.py runs a headless `claude -p` with this mod and writes it one
// request per line as a prompt: `{"ask": {session_id, after_id?, before_id?, limit?}, "out": "<file>"}`. The hook calls Claude
// Code's own tool for a cloud session's events, writes the page to `out`, and drops the prompt, so no model is ever called and
// athena never sees a credential. The drop's reason is the answer: `ok`, or `error: <why>`.
import type { Register } from 'claude-code'

const TOOL = 'mcp__claude-code-remote__list_events'

export const register: Register = on => {
  on('prompt.submit', async ($, e) => {
    try {
      const { ask, out } = JSON.parse(e.text) as { ask: Record<string, unknown>; out: string }
      const got = (await $.tool.call({ tool: TOOL, ...ask } as Parameters<typeof $.tool.call>[0])) as { text?: string; deny?: string }
      if (typeof got.text !== 'string') return { drop: `error: ${got.deny ?? 'the events tool gave no text'}` }
      await $.fs.write(out, got.text)
      return { drop: 'ok' }
    } catch (error) {
      return { drop: `error: ${error instanceof Error ? error.message : String(error)}` }
    }
  })
}
