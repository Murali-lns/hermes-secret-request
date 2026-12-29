// Simulated check of desktop/plugin.js: loads the real file with stubbed SDK modules and
// verifies what it registers. Not an in-app render. Run: node --test tests/
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const root = join(fileURLToPath(import.meta.url), '..', '..')

async function loadPlugin() {
  const dir = mkdtempSync(join(tmpdir(), 'sr-'))
  writeFileSync(
    join(dir, 'sdk.mjs'),
    `const comp = name => props => ({ name, props })
export const atom = v => { let x = v; return { get: () => x, set: n => { x = n } } }
export const host = { notify: () => {} }
export const queryClient = { invalidateQueries: () => {} }
export const useQuery = () => ({ data: globalThis.srPending ?? null })
export const useValue = a => a.get()
export const PALETTE_AREA = 'palette'
export const [Button, Codicon, ConfirmDialog, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Tip] =
  ['Button','Codicon','ConfirmDialog','Dialog','DialogContent','DialogDescription','DialogFooter','DialogHeader','DialogTitle','Input','Tip'].map(comp)
`
  )
  writeFileSync(join(dir, 'react.mjs'), 'export const useEffect = () => {}; export const useRef = v => ({ current: v }); export const useState = v => [v, () => {}]\n')
  writeFileSync(join(dir, 'jsx.mjs'), 'export const jsx = (t, p) => ({ t, p }); export const jsxs = jsx\n')
  const src = readFileSync(join(root, 'desktop', 'plugin.js'), 'utf8')
    .replace("'@hermes/plugin-sdk'", `'${pathToFileURL(join(dir, 'sdk.mjs'))}'`)
    .replace("'react/jsx-runtime'", `'${pathToFileURL(join(dir, 'jsx.mjs'))}'`)
    .replace("from 'react'", `from '${pathToFileURL(join(dir, 'react.mjs'))}'`)
  const file = join(dir, 'plugin.mjs')
  writeFileSync(file, src)
  return (await import(pathToFileURL(file))).default
}

test('registers the status bar watcher and two palette commands', async () => {
  const plugin = await loadPlugin()
  const seen = []
  plugin.register({ register: c => seen.push(c), rest: async () => ({}) })
  assert.equal(plugin.id, 'secret-request')
  assert.deepEqual(seen.map(c => c.area), ['statusBar.right', 'palette', 'palette'])
  assert.ok(seen.slice(1).every(c => typeof c.data.run === 'function'))
})

test('imports only the SDK, react and react/jsx-runtime', () => {
  const src = readFileSync(join(root, 'desktop', 'plugin.js'), 'utf8')
  const specs = [...src.matchAll(/from '([^']+)'/g)].map(m => m[1])
  assert.deepEqual([...new Set(specs)].sort(), ['@hermes/plugin-sdk', 'react', 'react/jsx-runtime'])
  assert.ok(!/document\.querySelector|eval\(|new Function/.test(src))
})

test('the password field is masked by default and the value only goes to /answer', () => {
  const src = readFileSync(join(root, 'desktop', 'plugin.js'), 'utf8')
  assert.match(src, /\[shown, setShown\] = useState\(false\)/)
  assert.match(src, /type: shown \? 'text' : 'password'/)
  assert.match(src, /send\('\/answer', \{ id: request\.id, value \}/)
  assert.ok(!/composer|insertText|writeClipboard|localStorage|storage\.set/.test(src))
})

test('the status bar item takes no space until there is a request or a saved value', async () => {
  const plugin = await loadPlugin()
  const seen = []
  plugin.register({ register: c => seen.push(c), rest: async () => ({}) })
  const watcher = seen[0].render()
  const classes = pending => {
    globalThis.srPending = pending
    const out = watcher.t(watcher.p)
    delete globalThis.srPending
    return out.p.className.split(' ')
  }
  assert.deepEqual(classes({ requests: [], saved: [] }), ['hidden'])
  assert.ok(classes({ requests: [], saved: [{ name: 'A', expires_in_minutes: 5 }] }).includes('inline-flex'))
  assert.ok(classes({ requests: [{ id: '1', name: 'A' }], saved: [] }).includes('inline-flex'))
})
