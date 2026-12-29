import { Alert, Button, Group, SegmentedControl, Select, Stack, Text } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import type { ColDef, SelectionChangedEvent } from 'ag-grid-community'
import { themeQuartz } from 'ag-grid-community'
import { AgGridReact } from 'ag-grid-react'
import { useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'

import { api, enc, queryClient, showError, showSaved } from '../api'
import { SelectEditor } from '../grid/SelectEditor'
import { tickFilter } from '../grid/TickFilter'
import { confirm, Pending, useUnsavedGuard } from '../ui'
import { useClient } from './ClientPage'

interface FileInfo { name: string; fields: number; review: number; mapped: number; error: string | null }
interface Table { version: string; status_mode: boolean; columns: string[]; editable: string[]; rows: Record<string, string>[] }
interface Master { fields: string[]; instances: Record<string, number> }
type Row = Record<string, string> & { _index: string }
type Edits = Record<number, Record<string, string>>

const FLAGS = ['required', 'active', 'pending', 'denied', 'cancelled', 'discontinue', 'onhold']
const ORDER = [
  'position', 'field_name', 'master_field', 'instance', 'confidence', 'mapping_note', 'description',
  'datatype', 'dataformat', 'allowed_values', ...FLAGS, 'rules', 'category',
]
const WIDTHS: Record<string, number> = {
  position: 90, field_name: 220, master_field: 220, instance: 100, confidence: 110, mapping_note: 280,
  description: 300, rules: 300, allowed_values: 220,
}

export function Mapping() {
  const { base } = useClient()
  const [params, setParams] = useSearchParams()
  const files = useQuery({ queryKey: ['metadata', base], queryFn: () => api<FileInfo[]>(`${base}/metadata`) })
  const master = useQuery({ queryKey: ['master-fields'], queryFn: () => api<Master>('/master-fields') })
  const name = params.get('file') ?? files.data?.find((f) => f.review)?.name ?? files.data?.[0]?.name
  const table = useQuery({
    queryKey: ['metadata', base, name],
    queryFn: () => api<Table>(`${base}/metadata/${enc(name!)}`),
    enabled: !!name,
    gcTime: 0,
  })

  if (!files.data) return <Pending error={files.error} />
  if (!name) return <Text c="dimmed">No metadata yet. Run the Metadata step from the Pipeline tab.</Text>

  return (
    <Stack>
      <Select label="Metadata file" w={420} value={name} allowDeselect={false}
        data={files.data.map((f) => ({ value: f.name, label: `${f.name.replace('.txt', '')}  (${f.review} to review)` }))}
        onChange={(v) => v && setParams((p) => { p.set('file', v); return p })} />
      {table.data && master.data
        ? <Editor key={`${name}:${table.data.version}`} name={name} table={table.data} master={master.data} reload={() => table.refetch()} />
        : <Pending error={table.error ?? master.error} />}
    </Stack>
  )
}

function Editor({ name, table, master, reload }: { name: string; table: Table; master: Master; reload: () => void }) {
  const { client, base, pipeline } = useClient()
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const filter = params.get('filter') ?? 'all'
  const [edits, setEdits] = useState<Edits>({})
  const [selected, setSelected] = useState<number[]>([])
  const dirty = Object.keys(edits).length > 0
  useUnsavedGuard(dirty, ['file'])

  const rows: Row[] = useMemo(
    () => table.rows.map((r, i) => Object.assign(
      { ...r, ...edits[i], _index: String(i) },
      // filter on the saved value, so a row does not vanish while it is being edited
      { filterValue: (column: string) => r[column] ?? '' },
    ) as unknown as Row),
    [table, edits],
  )
  // judged on the saved values so a row does not vanish while it is being edited
  const visible = rows.filter((_, i) => {
    const saved = table.rows[i]
    if (filter === 'review') return saved.mapping_note.startsWith('REVIEW')
    if (filter === 'unmapped') return !saved.master_field
    return true
  })

  const change = (index: number, values: Record<string, string>) =>
    setEdits((all) => {
      const next = { ...all[index], ...values }
      for (const key of Object.keys(next)) if (next[key] === table.rows[index][key]) delete next[key]
      const result = { ...all, [index]: next }
      if (!Object.keys(next).length) delete result[index]
      return result
    })

  const columns: ColDef<Row>[] = useMemo(() => ORDER.filter((c) => table.columns.includes(c)).map((c) => {
    const editable = table.editable.includes(c)
    const def: ColDef<Row> = {
      colId: c,
      headerName: c.replaceAll('_', ' '),
      width: WIDTHS[c] ?? 130,
      pinned: c === 'field_name' || c === 'position' ? 'left' : undefined,
      editable,
      valueGetter: (p) => p.data?.[c] ?? '',
      valueSetter: (p) => {
        change(Number(p.data._index), { [c]: String(p.newValue ?? '') })
        return true
      },
      cellClassRules: {
        'cell-changed': (p) => !!p.data && p.data[c] !== table.rows[Number(p.data._index)][c],
      },
      tooltipValueGetter: (p) => String(p.value ?? ''),
    }
    if (c === 'master_field') {
      def.cellEditor = SelectEditor
      def.cellEditorParams = { options: master.fields.map((f) => ({ value: f, label: f })), blankLabel: 'No mapping' }
      def.cellEditorPopup = true
      def.cellEditorPopupPosition = 'over'
    } else if (c === 'instance') {
      def.cellEditor = 'agSelectCellEditor'
      def.cellEditorParams = (p: { data: Row }) => {
        const limit = master.instances[p.data.master_field.split('.')[0]] ?? 0
        return { values: ['', ...Array.from({ length: limit }, (_, i) => String(i + 1))] }
      }
    } else if (FLAGS.includes(c)) {
      def.cellEditor = 'agSelectCellEditor'
      def.cellEditorParams = { values: ['Y', 'N'] }
      def.width = 100
    } else if (c === 'confidence') {
      def.cellClassRules = {
        'cell-low': (p) => !!p.value && Number(p.value) < 0.5,
        'cell-mid': (p) => Number(p.value) >= 0.5 && Number(p.value) < 0.8,
      }
    }
    return def
  }), [table, master])

  const save = useMutation({
    mutationFn: () => api(`${base}/metadata/${enc(name)}`, 'PUT', {
      version: table.version,
      changes: Object.entries(edits).map(([index, values]) => ({ index: Number(index), values })),
    }),
    onSuccess: () => {
      setEdits({})
      showSaved('Mapping saved')
      queryClient.invalidateQueries({ queryKey: ['metadata', base] })
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      reload()
    },
    onError: showError,
  })

  const target = pipeline.targets.find((t) => `${t.label}.txt` === name)
  const remap = useMutation({
    mutationFn: () => api<{ id: number }>(`${base}/runs`, 'POST', {
      command: 'metadata',
      options: { map: true, product: target!.product, filetype: target!.filetype, pharmcode: target!.pharmcode },
    }),
    onSuccess: ({ id }) => navigate(`${base}/runs/${id}`),
    onError: showError,
  })

  const approve = () => selected.forEach((i) => change(i, { mapping_note: '' }))
  const toReview = table.rows.filter((r) => r.mapping_note.startsWith('REVIEW')).length

  return (
    <Stack gap="sm">
      {table.status_mode && table.rows.every((r) => !r.master_field) && (
        <Alert color="yellow">No field is mapped yet. Use “Map blank fields” to have them mapped.</Alert>
      )}
      <Group justify="space-between">
        <SegmentedControl value={filter} onChange={(v) => setParams((p) => { p.set('filter', v); return p })}
          data={[
            { value: 'all', label: `All (${table.rows.length})` },
            { value: 'review', label: `Needs review (${toReview})` },
            { value: 'unmapped', label: `Unmapped (${table.rows.filter((r) => !r.master_field).length})` },
          ]} />
        <Group>
          <Button variant="light" disabled={!selected.length} onClick={approve}>Approve selected</Button>
          <Button variant="default" disabled={!target || dirty} loading={remap.isPending}
            onClick={() => confirm('Map blank fields', 'The AI service will be asked to map fields that have no mapping.', 'Start', () => remap.mutate())}>
            Map blank fields
          </Button>
          <Button variant="default" disabled={!dirty} onClick={() => setEdits({})}>Discard</Button>
          <Button disabled={!dirty} loading={save.isPending} onClick={() => save.mutate()}>
            Save{dirty ? ` (${Object.keys(edits).length} row${Object.keys(edits).length > 1 ? 's' : ''})` : ''}
          </Button>
        </Group>
      </Group>
      <Text size="xs" c="dimmed">Double-click a cell to edit. Tick rows and approve to clear their review note, then save.</Text>
      <div style={{ height: '60vh' }}>
        <AgGridReact<Row>
          theme={themeQuartz}
          rowData={visible}
          columnDefs={columns}
          getRowId={(p) => p.data._index}
          rowSelection={{ mode: 'multiRow', selectAll: 'filtered' }}
          selectionColumnDef={{ pinned: 'left' }}
          onSelectionChanged={(e: SelectionChangedEvent<Row>) => setSelected(e.api.getSelectedRows().map((r) => Number(r._index)))}
          enableFilterHandlers
          defaultColDef={{ resizable: true, sortable: true, filter: tickFilter }}
          stopEditingWhenCellsLoseFocus
          tooltipShowDelay={400}
        />
      </div>
    </Stack>
  )
}
