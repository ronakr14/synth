import { Alert, Anchor, Button, Code, Group, Stack, Switch, Table, Text, Title } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'

import { api, queryClient, showError } from '../api'
import type { Run } from '../types'
import { Pending, StateBadge } from '../ui'
import { useClient } from './ClientPage'

const active = (run?: Run) => run?.status === 'running' || run?.status === 'queued'
const when = (value: string | null) => (value ? new Date(value).toLocaleString() : '')
const commandText = (run: Run) => `synth ${run.command} -c ${run.client} ${run.args.join(' ')}`.trim()

export function RunList() {
  const { base } = useClient()
  const runs = useQuery({ queryKey: ['runs', base], queryFn: () => api<Run[]>(`${base}/runs`), refetchInterval: 3000 })
  if (!runs.data) return <Pending error={runs.error} />
  if (!runs.data.length) return <Text c="dimmed">No runs yet. Start one from the Pipeline tab.</Text>
  return (
    <Table highlightOnHover>
      <Table.Thead>
        <Table.Tr><Table.Th>Run</Table.Th><Table.Th>Status</Table.Th><Table.Th>Command</Table.Th><Table.Th>By</Table.Th><Table.Th>Created</Table.Th></Table.Tr>
      </Table.Thead>
      <Table.Tbody>
        {runs.data.map((r) => (
          <Table.Tr key={r.id}>
            <Table.Td><Anchor component={Link} to={`${base}/runs/${r.id}`}>#{r.id}</Anchor></Table.Td>
            <Table.Td><StateBadge state={r.status} /></Table.Td>
            <Table.Td><Code>{commandText(r)}</Code></Table.Td>
            <Table.Td>{r.username}</Table.Td>
            <Table.Td>{when(r.created)}</Table.Td>
          </Table.Tr>
        ))}
      </Table.Tbody>
    </Table>
  )
}

interface Line { level: string; text: string }
interface Chunk { lines: Line[]; offset: number; level: string; more: boolean }

/** Follows a run log, fetching only what was appended since the last request. */
function Log({ runId, live, debug }: { runId: number; live: boolean; debug: boolean }) {
  const [lines, setLines] = useState<Line[]>([])
  const box = useRef<HTMLPreElement>(null)
  const follow = useRef(true)

  useEffect(() => {
    let stopped = false
    let timer: number | undefined
    let offset = 0
    let level = 'INFO'
    setLines([])
    const poll = async () => {
      let more = false
      try {
        const chunk = await api<Chunk>(`/runs/${runId}/log?offset=${offset}&level=${level}&debug=${debug}`)
        if (stopped) return
        offset = chunk.offset
        level = chunk.level
        more = chunk.more
        if (chunk.lines.length) setLines((all) => all.concat(chunk.lines))
      } catch {
        // a missed poll is retried below
      }
      if (!stopped && (more || live)) timer = window.setTimeout(poll, more ? 0 : 1500)
    }
    poll()
    return () => {
      stopped = true
      window.clearTimeout(timer)
    }
    // when `live` turns off, the effect runs once more and reads the whole log
  }, [runId, live, debug])

  useEffect(() => {
    if (follow.current && box.current) box.current.scrollTop = box.current.scrollHeight
  }, [lines])

  return (
    <pre className="log" ref={box} onScroll={(e) => {
      const el = e.currentTarget
      follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
    }}>
      {lines.length === 0 ? 'No log output yet.' : lines.map((l, i) => <div key={i} className={l.level}>{l.text}</div>)}
    </pre>
  )
}

export function RunDetail() {
  const { client, base } = useClient()
  const runId = Number(useParams().runId)
  const navigate = useNavigate()
  const [debug, setDebug] = useState(false)
  const run = useQuery({
    queryKey: ['run', runId],
    queryFn: () => api<Run>(`/runs/${runId}`),
    refetchInterval: (q) => (active(q.state.data) ? 1500 : false),
  })
  const status = run.data?.status

  useEffect(() => {
    queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
  }, [status])

  const cancel = useMutation({
    mutationFn: () => api(`/runs/${runId}/cancel`, 'POST'),
    onSuccess: () => run.refetch(),
    onError: showError,
  })

  const again = useMutation({
    mutationFn: () => api<{ id: number }>(`/runs/${runId}/rerun`, 'POST'),
    onSuccess: ({ id }) => navigate(`${base}/runs/${id}`),
    onError: showError,
  })

  if (!run.data) return <Pending error={run.error} />
  const r = run.data
  return (
    <Stack>
      <Group justify="space-between">
        <Group>
          <Title order={3}>Run #{r.id}: {r.command}</Title>
          <StateBadge state={r.status} />
        </Group>
        <Group>
          <Switch label="Show debug detail" checked={debug} onChange={(e) => setDebug(e.currentTarget.checked)} />
          {active(r) && <Button color="red" variant="light" onClick={() => cancel.mutate()}>Cancel</Button>}
          {!active(r) && <Button variant="light" onClick={() => again.mutate()} loading={again.isPending}>Run again</Button>}
          <Button component={Link} to={base}>Back to pipeline</Button>
        </Group>
      </Group>
      <Text size="sm" c="dimmed">
        Started by {r.username} {when(r.created)}{r.finished ? `, finished ${when(r.finished)}` : ''} · <Code>{commandText(r)}</Code>
      </Text>
      {r.status === 'queued' && <Alert>Waiting for another run to finish.</Alert>}
      {r.errors?.map((e, i) => (
        <Alert key={i} color={r.status === 'failed' ? 'red' : 'orange'} title={e.hint ?? 'Error'}>
          <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>{e.message}</Text>
        </Alert>
      ))}
      <Log key={runId} runId={runId} live={active(r)} debug={debug} />
    </Stack>
  )
}
