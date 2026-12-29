import { Alert, Badge, Center, Loader } from '@mantine/core'
import { modals } from '@mantine/modals'
import { useEffect } from 'react'
import { useBlocker } from 'react-router-dom'

import type { RunStatus, StepState } from './types'

const STATES: Record<StepState | RunStatus, [string, string]> = {
  done: ['green', 'Done'],
  succeeded: ['green', 'Succeeded'],
  not_started: ['gray', 'Not started'],
  blocked: ['gray', 'Waiting'],
  needs_review: ['yellow', 'Needs review'],
  stale: ['orange', 'Out of date'],
  failed: ['red', 'Failed'],
  cancelled: ['gray', 'Cancelled'],
  interrupted: ['orange', 'Interrupted'],
  queued: ['blue', 'Queued'],
  running: ['blue', 'Running'],
}

export function StateBadge({ state }: { state: StepState | RunStatus }) {
  const [color, label] = STATES[state]
  return <Badge color={color} variant="light">{label}</Badge>
}

/** Loading spinner or error message for a query that has no data yet. */
export function Pending({ error }: { error: Error | null }) {
  if (error) return <Alert color="red" title="Could not load">{error.message}</Alert>
  return <Center p="xl"><Loader /></Center>
}

export function confirm(title: string, message: string, label: string, onConfirm: () => void) {
  modals.openConfirmModal({
    title,
    children: message,
    labels: { confirm: label, cancel: 'Cancel' },
    onConfirm,
  })
}

/** Ask before leaving (or switching file/filter) while there are unsaved edits. */
export function useUnsavedGuard(dirty: boolean, watchSearch: string[] = []) {
  const blocker = useBlocker(({ currentLocation, nextLocation }) => {
    if (!dirty) return false
    if (currentLocation.pathname !== nextLocation.pathname) return true
    const a = new URLSearchParams(currentLocation.search)
    const b = new URLSearchParams(nextLocation.search)
    return watchSearch.some((key) => a.get(key) !== b.get(key))
  })

  useEffect(() => {
    if (blocker.state !== 'blocked') return
    modals.openConfirmModal({
      title: 'Discard unsaved changes?',
      children: 'Your edits on this page have not been saved.',
      labels: { confirm: 'Discard', cancel: 'Keep editing' },
      confirmProps: { color: 'red' },
      onConfirm: () => blocker.proceed(),
      onCancel: () => blocker.reset(),
      onClose: () => blocker.state === 'blocked' && blocker.reset(),
    })
  }, [blocker.state])

  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => e.preventDefault()
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
}
