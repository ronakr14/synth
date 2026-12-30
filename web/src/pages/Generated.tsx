import { Anchor, Badge, Button, Checkbox, Group, MultiSelect, Stack, Switch, Table, Text, TextInput } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { api, enc, queryClient, showError, showSaved } from '../api'
import { confirm, Pending } from '../ui'
import { useClient } from './ClientPage'
import { OpenFile } from './Files'

interface GeneratedFile {
  name: string
  path: string
  size: number
  generated: string
  pharmcode: string
  filetype: string
  product: string
  type: 'normal' | 'validation' | 'schema' | 'other'
  variant: string
  edited: boolean
  has_map: boolean
}

const FILTERS = [
  ['pharmcode', 'Pharmcode'], ['filetype', 'Filetype'], ['product', 'Product'], ['type', 'Test case type'],
] as const

const TYPES: Record<GeneratedFile['type'], string> = {
  normal: 'Normal', validation: 'Validation', schema: 'Schema', other: 'Other',
}

const label = (key: string, value: string) => (key === 'type' ? TYPES[value as GeneratedFile['type']] : value)

const sizeText = (bytes: number) => (bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`)

async function downloadZip(url: string, paths: string[], name: string) {
  const response = await fetch(`/api${url}`, {
    method: 'POST',
    headers: { 'X-Synth': '1', 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths }),
  })
  if (!response.ok) throw new Error((await response.json().catch(() => null))?.detail ?? `Request failed (${response.status})`)
  const link = document.createElement('a')
  link.href = URL.createObjectURL(await response.blob())
  link.download = name
  link.click()
  URL.revokeObjectURL(link.href)
}

export function Generated() {
  const [params, setParams] = useSearchParams()
  const path = params.get('path')

  if (!path) return <GeneratedList />
  return (
    <Stack gap="xs">
      <Button size="compact-xs" variant="subtle" w="fit-content"
        onClick={() => setParams((p) => { p.delete('path'); return p })}>
        « Back to generated files
      </Button>
      <OpenFile key={path} path={path} />
    </Stack>
  )
}

function GeneratedList() {
  const { client, base } = useClient()
  const [params, setParams] = useSearchParams()
  const [ticked, setTicked] = useState<Set<string>>(new Set())
  const deleted = params.get('deleted') === '1'
  const files = useQuery({
    queryKey: ['generated', base, deleted],
    queryFn: () => api<GeneratedFile[]>(`${base}/generated?deleted=${deleted}`),
  })

  // the filters live in the URL, so they survive opening a file and reloading the page
  const change = (update: (p: URLSearchParams) => void) => {
    setTicked(new Set())
    setParams((p) => { update(p); return p }, { replace: true })
  }
  const set = (key: string, value: string) => change((p) => (value ? p.set(key, value) : p.delete(key)))

  const search = params.get('name') ?? ''
  const from = params.get('from') ?? ''
  const to = params.get('to') ?? ''

  const all = files.data ?? []
  const shown = all.filter((f) =>
    FILTERS.every(([key]) => {
      const chosen = params.getAll(key)
      return !chosen.length || chosen.includes(f[key])
    })
    && f.name.toLowerCase().includes(search.toLowerCase())
    && (!from || f.generated.slice(0, 10) >= from)
    && (!to || f.generated.slice(0, 10) <= to))
  // only rows the filters still show, so a bulk action never touches a hidden file
  const selected = shown.filter((f) => ticked.has(f.path)).map((f) => f.path)

  const move = useMutation({
    mutationFn: (paths: string[]) => api<{ count: number }>(`${base}/generated/${deleted ? 'restore' : 'delete'}`, 'POST', { paths }),
    onSuccess: ({ count }) => {
      showSaved(`${deleted ? 'Restored' : 'Deleted'} ${count} file(s)`)
      setTicked(new Set())
    },
    onError: showError,
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['generated', base] })
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
    },
  })

  const zip = useMutation({
    mutationFn: (paths: string[]) => downloadZip(`${base}/generated/zip`, paths, `${client}_generated.zip`),
    onError: showError,
  })

  const remove = (paths: string[]) => {
    if (deleted) move.mutate(paths)
    else confirm('Delete generated files',
      `Delete ${paths.length} file(s)? A validation file's test case map goes with it. You can restore them with "Show deleted".`,
      'Delete', () => move.mutate(paths))
  }

  const tick = (path: string, on: boolean) => setTicked((old) => {
    const next = new Set(old)
    if (on) next.add(path)
    else next.delete(path)
    return next
  })

  if (!files.data) return <Pending error={files.error} />
  const action = deleted ? 'Restore' : 'Delete'
  const color = deleted ? 'blue' : 'red'
  return (
    <Stack gap="sm">
      <Group grow align="flex-start">
        {FILTERS.map(([key, title]) => {
          const chosen = params.getAll(key)
          const values = [...new Set([...all.map((f) => f[key]), ...chosen])].filter(Boolean).sort()
          return (
            <MultiSelect key={key} label={title} placeholder={chosen.length ? undefined : 'All'} clearable searchable
              data={values.map((value) => ({ value, label: label(key, value) }))} value={chosen}
              onChange={(next) => change((p) => {
                p.delete(key)
                next.forEach((v) => p.append(key, v))
              })} />
          )
        })}
      </Group>
      <Group align="flex-end">
        <TextInput label="File name" placeholder="Search" value={search} onChange={(e) => set('name', e.target.value)} />
        <TextInput type="date" label="Generated from" value={from} onChange={(e) => set('from', e.target.value)} />
        <TextInput type="date" label="Generated to" value={to} onChange={(e) => set('to', e.target.value)} />
        <Switch label="Show deleted" mb={6} checked={deleted}
          onChange={(e) => set('deleted', e.currentTarget.checked ? '1' : '')} />
        <Button variant="subtle" onClick={() => change((p) => {
          for (const key of [...FILTERS.map(([k]) => k), 'name', 'from', 'to']) p.delete(key)
        })}>Clear filters</Button>
      </Group>

      <Group justify="space-between">
        <Text size="sm" c="dimmed">{shown.length} of {all.length} file(s) shown, {selected.length} ticked</Text>
        <Group gap="xs">
          <Button size="xs" variant="default" disabled={!selected.length} loading={zip.isPending}
            onClick={() => zip.mutate(selected)}>Download zip</Button>
          <Button size="xs" variant="light" color={color} disabled={!selected.length} loading={move.isPending}
            onClick={() => remove(selected)}>{action} ticked</Button>
        </Group>
      </Group>

      {!shown.length ? (
        <Text c="dimmed">
          {all.length ? 'No file matches the filters.' : deleted ? 'No deleted files.' : 'No generated files yet.'}
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={900}>
          <Table highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox aria-label="Tick all shown files" checked={selected.length === shown.length}
                    indeterminate={selected.length > 0 && selected.length < shown.length}
                    onChange={(e) => setTicked(new Set(e.currentTarget.checked ? shown.map((f) => f.path) : []))} />
                </Table.Th>
                <Table.Th>File</Table.Th><Table.Th>Pharmcode</Table.Th><Table.Th>Filetype</Table.Th>
                <Table.Th>Product</Table.Th><Table.Th>Type</Table.Th><Table.Th>Generated</Table.Th>
                <Table.Th>Size</Table.Th><Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {shown.map((f) => (
                <Table.Tr key={f.path}>
                  <Table.Td>
                    <Checkbox aria-label={`Tick ${f.name}`} checked={ticked.has(f.path)}
                      onChange={(e) => tick(f.path, e.currentTarget.checked)} />
                  </Table.Td>
                  <Table.Td style={{ wordBreak: 'break-all' }}>
                    {deleted ? <Text size="sm">{f.name}</Text> : (
                      <Anchor component="button" size="sm" ta="left"
                        onClick={() => setParams((p) => { p.set('path', f.path); return p })}>{f.name}</Anchor>
                    )}
                    {f.edited && <Badge size="xs" variant="light" ml={6}>edited</Badge>}
                    {f.has_map && <Badge size="xs" variant="light" color="gray" ml={6}>with test case map</Badge>}
                  </Table.Td>
                  <Table.Td>{f.pharmcode}</Table.Td>
                  <Table.Td>{f.filetype}</Table.Td>
                  <Table.Td>{f.product}</Table.Td>
                  <Table.Td>
                    {TYPES[f.type]}
                    {f.variant && <Text size="xs" c="dimmed">{f.variant.replaceAll('_', ' ')}</Text>}
                  </Table.Td>
                  <Table.Td>{new Date(f.generated).toLocaleString()}</Table.Td>
                  <Table.Td style={{ whiteSpace: 'nowrap' }}>{sizeText(f.size)}</Table.Td>
                  <Table.Td>
                    <Group gap="xs" wrap="nowrap" justify="flex-end">
                      {!deleted && (
                        <Anchor size="xs" href={`/api${base}/download?path=${enc(f.path)}`}>Download</Anchor>
                      )}
                      <Button size="compact-xs" variant="subtle" color={color} disabled={move.isPending}
                        onClick={() => remove([f.path])}>{action}</Button>
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Stack>
  )
}
