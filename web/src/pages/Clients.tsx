import { Anchor, Button, Group, Modal, Stack, Table, Text, TextInput, Title, Tooltip, Badge } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'

import { api, enc, showError } from '../api'
import type { Run, Step } from '../types'
import { Pending, StateBadge } from '../ui'

interface Row {
  name: string
  steps: Step[]
  last_run: Run | null
}

const COLORS: Record<string, string> = {
  done: 'green', needs_review: 'yellow', stale: 'orange', failed: 'red', running: 'blue', queued: 'blue',
}

export function Clients() {
  const navigate = useNavigate()
  const clients = useQuery({ queryKey: ['clients'], queryFn: () => api<Row[]>('/clients'), refetchInterval: 5000 })
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const create = useMutation({
    mutationFn: () => api<{ name: string }>('/clients', 'POST', { name }),
    onSuccess: (c) => navigate(`/clients/${enc(c.name)}/setup`),
    onError: showError,
  })
  const submit = (e: FormEvent) => {
    e.preventDefault()
    create.mutate()
  }

  if (!clients.data) return <Pending error={clients.error} />
  return (
    <Stack maw={1100}>
      <Group justify="space-between">
        <Title order={2}>Clients</Title>
        <Button onClick={() => setOpen(true)}>New client</Button>
      </Group>
      {clients.data.length === 0 ? (
        <Text c="dimmed">No clients yet. Create one to upload its requirement workbooks and generate data.</Text>
      ) : (
        <Table highlightOnHover>
          <Table.Thead>
            <Table.Tr><Table.Th>Client</Table.Th><Table.Th>Pipeline</Table.Th><Table.Th>Last run</Table.Th></Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {clients.data.map((c) => (
              <Table.Tr key={c.name}>
                <Table.Td><Anchor component={Link} to={`/clients/${enc(c.name)}`} fw={600}>{c.name}</Anchor></Table.Td>
                <Table.Td>
                  <Group gap={4}>
                    {c.steps.length === 0 && <Text size="sm" c="dimmed">Open to see the status</Text>}
                    {c.steps.map((s) => (
                      <Tooltip key={s.key} label={s.detail}>
                        <Badge color={COLORS[s.state] ?? 'gray'} variant={COLORS[s.state] ? 'filled' : 'outline'}>{s.title}</Badge>
                      </Tooltip>
                    ))}
                  </Group>
                </Table.Td>
                <Table.Td>
                  {c.last_run ? (
                    <Group gap="xs">
                      <StateBadge state={c.last_run.status} />
                      <Text size="sm">{c.last_run.command} by {c.last_run.username}</Text>
                    </Group>
                  ) : <Text size="sm" c="dimmed">none</Text>}
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
      <Modal opened={open} onClose={() => setOpen(false)} title="New client">
        <form onSubmit={submit}>
          <Stack>
            <TextInput label="Client name" description="Letters, digits, - and _" value={name}
              onChange={(e) => setName(e.target.value)} data-autofocus required />
            <Button type="submit" loading={create.isPending}>Create and set up</Button>
          </Stack>
        </form>
      </Modal>
    </Stack>
  )
}
