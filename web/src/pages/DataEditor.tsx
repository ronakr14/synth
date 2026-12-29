import { Alert, Button, Group, Select, Stack, Text } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import type { ColDef } from 'ag-grid-community'
import { themeQuartz } from 'ag-grid-community'
import { AgGridReact } from 'ag-grid-react'
import { useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { api, queryClient, showError, showSaved } from '../api'
import { tickFilter } from '../grid/TickFilter'
import { Pending, useUnsavedGuard } from '../ui'
import { useClient } from './ClientPage'

interface FileInfo { name: string; rows: number; using_root: boolean }
interface Table { version: string | null; header: string[]; rows: string[][]; root_rows: string[][]; min_rows: number }
interface Row { key: number; values: string[] }

export function DataEditor() {
  const { base } = useClient()
  const [params, setParams] = useSearchParams()
  const files = useQuery({ queryKey: ['master', base], queryFn: () => api<FileInfo[]>(`${base}/master`) })
  const name = params.get('file') ?? 'product.txt'
  const table = useQuery({
    queryKey: ['master', base, name],
    queryFn: () => api<Table>(`${base}/master/${name}`),
    gcTime: 0,
  })
  if (!files.data) return <Pending error={files.error} />
  return (
    <Stack>
      <Select label="Data file" w={420} value={name} allowDeselect={false}
        data={files.data.map((f) => ({
          value: f.name,
          label: `${f.name.replace('.txt', '').replace('_', ' ')}  (${f.using_root ? 'shared data' : `${f.rows} rows`})`,
        }))}
        onChange={(v) => v && setParams((p) => { p.set('file', v); return p })} />
      {table.data
        ? <Editor key={`${name}:${table.data.version}`} name={name} table={table.data} reload={() => table.refetch()} />
        : <Pending error={table.error} />}
    </Stack>
  )
}

function Editor({ name, table, reload }: { name: string; table: Table; reload: () => void }) {
  const { client, base } = useClient()
  const nextKey = useRef(table.rows.length)
  const [rows, setRows] = useState<Row[]>(() => table.rows.map((values, key) => ({ key, values })))
  const [selected, setSelected] = useState<number[]>([])
  const [dirty, setDirty] = useState(false)
  useUnsavedGuard(dirty, ['file'])

  const edit = (next: Row[] | ((r: Row[]) => Row[])) => {
    setRows(next)
    setDirty(true)
  }
  const newRow = (values: string[]): Row => ({ key: nextKey.current++, values })

  const addRow = () => edit((all) => {
    const values = table.header.map(() => '')
    if (table.header[0] === 'id') values[0] = String(Math.max(0, ...all.map((r) => Number(r.values[0]) || 0)) + 1)
    return [...all, newRow(values)]
  })

  const columns: ColDef<Row>[] = useMemo(() => table.header.map((h, i) => ({
    colId: h,
    headerName: h,
    width: h === 'id' ? 90 : 170,
    editable: true,
    valueGetter: (p) => p.data?.values[i] ?? '',
    valueSetter: (p) => {
      const value = String(p.newValue ?? '')
      edit((all) => all.map((r) => (r.key === p.data.key ? { ...r, values: r.values.map((v, n) => (n === i ? value : v)) } : r)))
      return true
    },
  })), [table])

  // filter on saved values so edited rows stay put; added rows always show
  const gridRows = useMemo(() => rows.map((r) => ({
    ...r,
    filterValue: (column: string) =>
      r.key < table.rows.length ? (table.rows[r.key][table.header.indexOf(column)] ?? '') : null,
  })), [rows, table])

  const save = useMutation({
    mutationFn: () => api(`${base}/master/${name}`, 'PUT', { version: table.version, rows: rows.map((r) => r.values) }),
    onSuccess: () => {
      setDirty(false)
      showSaved('Saved')
      queryClient.invalidateQueries({ queryKey: ['master', base] })
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      reload()
    },
    onError: showError,
  })

  return (
    <Stack gap="sm">
      {rows.length === 0 && (
        <Alert title="This client uses the shared data for this file">
          Add rows only if the client needs its own values{table.min_rows ? ` (at least ${table.min_rows})` : ''}.
          {table.root_rows.length > 0 && (
            <Group mt="xs">
              <Button size="xs" variant="light" onClick={() => edit(table.root_rows.map(newRow))}>Start from a copy of the shared data</Button>
            </Group>
          )}
        </Alert>
      )}
      <Group justify="space-between">
        <Group>
          <Button variant="light" onClick={addRow}>Add row</Button>
          <Button variant="light" color="red" disabled={!selected.length}
            onClick={() => { edit((all) => all.filter((r) => !selected.includes(r.key))); setSelected([]) }}>
            Delete selected
          </Button>
        </Group>
        <Button disabled={!dirty} loading={save.isPending} onClick={() => save.mutate()}>Save</Button>
      </Group>
      <Text size="xs" c="dimmed">Double-click a cell to edit. Values cannot contain “|”.</Text>
      <div style={{ height: '55vh' }}>
        <AgGridReact<Row>
          theme={themeQuartz}
          rowData={gridRows}
          columnDefs={columns}
          getRowId={(p) => String(p.data.key)}
          rowSelection={{ mode: 'multiRow' }}
          selectionColumnDef={{ pinned: 'left' }}
          onSelectionChanged={(e) => setSelected(e.api.getSelectedRows().map((r) => r.key))}
          enableFilterHandlers
          defaultColDef={{ resizable: true, sortable: true, filter: tickFilter }}
          stopEditingWhenCellsLoseFocus
        />
      </div>
    </Stack>
  )
}
