/**
 * Secret Request for Hermes Desktop.
 *
 * When the agent calls the request_secret tool, this plugin opens a masked dialog so you can
 * type a password, API key or token without it entering the chat. The value goes straight to
 * the plugin's own backend route (/api/plugins/secret-request/answer); the agent only ever
 * gets a {{secret:NAME}} reference.
 *
 * Polls GET /pending every 2 seconds while the app is open (names and reasons only).
 */

import {
  atom,
  Button,
  Codicon,
  ConfirmDialog,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  host,
  Input,
  PALETTE_AREA,
  queryClient,
  Tip,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'secret-request'
const KEY = [ID, 'pending']
let CTX = null

const $dismissed = atom(null) // request id the user closed with "Later"
const $confirmForget = atom(false)

const api = (path, opts) => CTX.rest(path, { timeoutMs: 15000, ...(opts || {}) })
const refresh = () => queryClient.invalidateQueries({ queryKey: KEY })

function usePending() {
  return useQuery({ queryKey: KEY, queryFn: () => api('/pending'), refetchInterval: 2000, retry: false })
}

function RequestDialog({ request }) {
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [shown, setShown] = useState(false)
  const field = useRef(null)
  const caret = useRef(null)

  useEffect(() => {
    setValue('')
    setBusy(false)
    setShown(false)
  }, [request.id])

  // Changing the field's type sends the cursor to the start; put it back.
  const show = next => {
    const el = field.current
    if (el) caret.current = [el.selectionStart, el.selectionEnd]
    setShown(next)
  }
  useEffect(() => {
    const el = field.current
    if (el && caret.current) {
      el.getBoundingClientRect() // forces layout, which is when Chromium resets the cursor
      el.setSelectionRange(...caret.current)
    }
    caret.current = null
  }, [shown])

  // Mask again when you switch away, so the value is not left readable on screen.
  useEffect(() => {
    const hide = () => show(false)
    window.addEventListener('blur', hide)
    return () => window.removeEventListener('blur', hide)
  }, [])

  const send = async (path, body, doneMessage) => {
    setBusy(true)
    setShown(false)
    try {
      await api(path, { method: 'POST', body })
      setValue('')
      host.notify({ kind: 'success', message: doneMessage })
    } catch (error) {
      host.notify({ kind: 'error', title: 'Secret Request', message: String(error?.message || error) })
    } finally {
      setBusy(false)
      refresh()
    }
  }

  const save = event => {
    event?.preventDefault?.()
    if (value) void send('/answer', { id: request.id, value }, `${request.name} saved. Hermes sees only {{secret:${request.name}}}.`)
  }

  return jsx(Dialog, {
    open: true,
    onOpenChange: open => {
      if (!open && !busy) $dismissed.set(request.id)
    },
    children: jsxs(DialogContent, {
      showCloseButton: false,
      children: [
        jsxs(DialogHeader, {
          children: [
            jsx(DialogTitle, { children: `Hermes is asking for ${request.name}` }),
            jsx(DialogDescription, {
              children: request.reason || 'The agent needs this secret to continue.'
            })
          ]
        }),
        jsxs('form', {
          className: 'grid gap-3',
          onSubmit: save,
          children: [
            jsx(Input, {
              ref: field,
              autoFocus: true,
              autoComplete: 'off',
              spellCheck: false,
              disabled: busy,
              onChange: event => setValue(event.target.value),
              placeholder: request.name,
              type: shown ? 'text' : 'password',
              value,
              suffix: jsx('button', {
                type: 'button',
                'aria-label': shown ? 'Hide what I type' : 'Show what I type',
                'aria-pressed': shown,
                title: shown ? 'Hide' : 'Show',
                disabled: busy,
                className: 'inline-flex items-center hover:text-foreground',
                // The Input's suffix slot ignores clicks unless its child opts back in.
                style: { pointerEvents: 'auto', cursor: 'pointer' },
                onMouseDown: event => event.preventDefault(), // keep the cursor in the field
                onClick: () => show(!shown),
                children: jsx(Codicon, { name: shown ? 'eye-closed' : 'eye' })
              })
            }),
            jsx('div', {
              className: 'text-xs text-(--ui-text-tertiary)',
              children:
                'The value is not added to the chat and is never shown to the agent. It is kept for 24 hours and used only inside the commands that reference it.'
            }),
            jsxs(DialogFooter, {
              children: [
                jsx(Button, {
                  type: 'button',
                  variant: 'ghost',
                  disabled: busy,
                  onClick: () => $dismissed.set(request.id),
                  children: 'Later'
                }),
                jsx(Button, {
                  type: 'button',
                  variant: 'ghost',
                  disabled: busy,
                  onClick: () => void send('/decline', { id: request.id }, `Declined ${request.name}.`),
                  children: 'Decline'
                }),
                jsx(Button, { type: 'submit', disabled: busy || !value, children: 'Save securely' })
              ]
            })
          ]
        })
      ]
    })
  })
}

function Watcher() {
  const { data } = usePending()
  const dismissed = useValue($dismissed)
  const confirmForget = useValue($confirmForget)
  const seen = useRef(null)
  const requests = data?.requests || []
  const saved = data?.saved || []
  const current = requests[0] || null

  useEffect(() => {
    const ids = requests.map(r => r.id)
    if (seen.current !== null) {
      for (const r of requests) {
        if (!seen.current.includes(r.id)) host.notify({ kind: 'info', title: 'Secret Request', message: `Hermes is asking for ${r.name}.` })
      }
    }
    seen.current = ids
  }, [requests.map(r => r.id).join(',')])

  const showDialog = current && current.id !== dismissed

  const chip =
    requests.length || saved.length
      ? jsx(Tip, {
          label: requests.length
            ? `Hermes is waiting for ${requests.map(r => r.name).join(', ')}. Click to answer.`
            : `Saved for the agent (values hidden): ${saved.map(s => `${s.name} (${s.expires_in_minutes} min left)`).join(', ')}. Click to forget them.`,
          children: jsxs('button', {
            type: 'button',
            className:
              'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] transition-colors hover:bg-(--chrome-action-hover) ' +
              (requests.length ? 'text-(--ui-accent)' : 'text-(--ui-text-tertiary) hover:text-foreground'),
            onClick: () => (requests.length ? $dismissed.set(null) : $confirmForget.set(true)),
            children: [jsx(Codicon, { name: 'key' }), requests.length ? `${requests.length} request` : String(saved.length)]
          })
        })
      : null

  return jsxs('span', {
    // The app paints every status bar item as a chip, so an empty one shows as a blank pill.
    // Hidden, not unmounted: the dialogs below live outside this element and must keep their state.
    className: chip ? 'inline-flex h-full' : 'hidden',
    children: [
      chip,
      showDialog ? jsx(RequestDialog, { request: current }) : null,
      jsx(ConfirmDialog, {
        open: confirmForget,
        onClose: () => $confirmForget.set(false),
        onConfirm: async () => {
          try {
            const out = await api('/forget', { method: 'POST', body: {} })
            host.notify({ kind: 'success', message: `Forgot ${out?.forgotten ?? 0} saved secret(s).` })
          } catch (error) {
            host.notify({ kind: 'error', title: 'Secret Request', message: String(error?.message || error) })
          }
          $confirmForget.set(false)
          refresh()
        },
        title: 'Forget every saved secret?',
        description: 'Commands that use their {{secret:NAME}} references will be blocked until the agent asks again.',
        confirmLabel: 'Forget all',
        destructive: true
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Secret Request',
  register(ctx) {
    CTX = ctx
    ctx.register({ id: 'watcher', area: 'statusBar.right', order: 125, render: () => jsx(Watcher, {}) })
    ctx.register({
      id: 'forget',
      area: PALETTE_AREA,
      data: {
        id: `${ID}.forget`,
        label: 'Secret Request: forget all saved secrets',
        keywords: ['secret', 'password', 'api key', 'token', 'forget'],
        run: () => $confirmForget.set(true)
      }
    })
    ctx.register({
      id: 'open',
      area: PALETTE_AREA,
      data: {
        id: `${ID}.open`,
        label: 'Secret Request: show waiting request',
        keywords: ['secret', 'password', 'api key', 'token'],
        run: () => $dismissed.set(null)
      }
    })
  }
}
