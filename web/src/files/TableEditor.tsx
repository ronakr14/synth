import { Alert, Button, Group, Modal, Select, Stack, Text, TextInput } from '@mantine/core'
import { useMutation } from '@tanstack/react-query'
import type { ColDef, GridApi, IRowNode } from 'ag-grid-community'
import { themeQuartz } from 'ag-grid-community'
import { AgGridReact } from 'ag-grid-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'

import { api, enc, queryClient, showError, showSaved } from '../api'
import { SelectEditor, type Option } from '../grid/SelectEditor'
import { tickFilter } from '../grid/TickFilter'
import { useClient } from '../pages/ClientPage'
import { confirm, useUnsavedGuard } from '../ui'
import type { FileData, SaveMode } from './types'

/** One grid row. `original` is the row number in the file, or null for a row not saved yet. */
interface Row {
  key: number
  original: number | null
  source: number | null
  values: string[]
  saved: string[]
  extra: string[] // test case map columns, read-only
  filterValue: (column: string) => string | null
}

const PINNED: Record<string, string[]> = { testcase: ['TCID'], context: ['id', 'pharmcode'] }
const MAP_COLUMNS = ['TCID', 'Field', 'Rule_Violated', 'Expected_Result']
const WIDTHS: Record<string, number> = { Rule_Violated: 420, Field: 220, id: 90, TCID: 110 }
const OPTIONAL = ['payer_id_2', 'payer_id_3', 'dxcode_2', 'caregiver_id']

export function TableEditor({ file, reload }: { file: FileData; reload: () => void }) {
  const { client, base } = useClient()
  const [params, setParams] = useSearchParams()
  const { header, kind, editable } = file

  // schema violation files have rows longer than the header
  const width = useMemo(() => Math.max(header.length, ...file.rows.map((r) => r.length)), [file])
  const columnIds = useMemo(() => Array.from({ length: width }, (_, i) => `c${i}`), [width])
  const mapColumns = useMemo(() => {
    if (!file.map) return []
    return MAP_COLUMNS.map((name) => ({ name, index: file.map!.header.indexOf(name) })).filter((c) => c.index >= 0)
  }, [file])

  const nextKey = useRef(0)
  const makeRow = (values: string[], original: number | null, extra: string[], source: number | null = null): Row => {
    const row: Row = {
      key: nextKey.current++, original, source, values, saved: values, extra,
      filterValue: (column) => {
        if (row.original === null) return null
        if (column.startsWith('m')) return row.extra[Number(column.slice(1))] ?? ''
        return row.saved[Number(column.slice(1))] ?? ''
      },
    }
    return row
  }

  const initial = useMemo(() => {
    const byRow = new Map((file.map?.rows ?? []).map((m) => [Number(m[0]) - 1, m]))
    return file.rows.map((values, i) => makeRow(values, i, mapColumns.map((c) => byRow.get(i)?.[c.index] ?? '')))
  }, [file])

  const [rows, setRows] = useState<Row[]>(initial)
  const [shown, setShown] = useState(initial.length)
  const [ticked, setTicked] = useState(0)
  const [bulk, setBulk] = useState(false)
  const [openCopy, setOpenCopy] = useState<string | null>(null)
  const grid = useRef<GridApi<Row> | null>(null)

  const changedCells = (row: Row) =>
    row.original === null ? [] : row.values.flatMap((v, i) => (v !== (row.saved[i] ?? '') ? [i] : []))
  const added = rows.filter((r) => r.original === null)
  const kept = new Set(rows.map((r) => r.original))
  const deleted = initial.flatMap((r) => (kept.has(r.original) ? [] : [r.original!]))
  const edited = rows.filter((r) => changedCells(r).length)
  const changes = added.length + deleted.length + edited.length
  const dirty = changes > 0 && !openCopy
  useUnsavedGuard(dirty, ['path'])

  useEffect(() => {
    // after "save as copy": leave only once the guard has seen there is nothing to lose
    if (openCopy) setParams((p) => { p.set('path', openCopy); return p })
  }, [openCopy])

  const save = useMutation({
    mutationFn: (mode: SaveMode) => api<{ path: string }>(`${base}/file`, 'PUT', {
      path: file.path,
      version: file.version,
      mode,
      updates: Object.fromEntries(edited.map((r) => [r.original, Object.fromEntries(changedCells(r).map((i) => [i, r.values[i]]))])),
      deletes: deleted,
      appends: added.map((r) => ({ values: r.values, source: r.source })),
    }),
    onSuccess: ({ path }, mode) => {
      showSaved(mode === 'copy' ? `Saved as ${path.split('/').pop()}` : 'File saved')
      queryClient.invalidateQueries({ queryKey: ['files', base] })
      queryClient.invalidateQueries({ queryKey: ['generated', base] })
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      if (mode === 'copy') setOpenCopy(path)
      else reload()
    },
    onError: showError,
  })

  // --- editing
  const column = (name: string) => header.indexOf(name)

  const withValue = (row: Row, index: number, value: string): Row => {
    const values = [...row.values]
    while (values.length <= index) values.push('')
    values[index] = value
    // choosing a scenario fixes the journey step it starts at
    if (kind === 'context' && index === column('scenario_code') && file.sequences?.[value]) {
      values[column('scenarios_sequence')] = file.sequences[value]
    }
    return { ...row, values }
  }

  const setValue = (keys: Set<number>, index: number, value: string) =>
    setRows((all) => all.map((r) => {
      if (!keys.has(r.key)) return r
      return withValue(r, index, value)
    }))

  /** Ticked rows that the filters still show; hidden rows are never touched by a bulk action. */
  const selected = () => {
    const found: Row[] = []
    grid.current?.forEachNodeAfterFilter((node: IRowNode<Row>) => {
      if (node.isSelected() && node.data) found.push(node.data)
    })
    return found
  }

  const nextId = (all: Row[]) => {
    const name = kind === 'testcase' ? 'TCID' : kind === 'context' ? 'id' : null
    if (!name) return null
    const index = column(name)
    const highest = Math.max(0, ...all.map((r) => Number((r.values[index] ?? '').replace(/\D/g, '')) || 0))
    return { index, value: (n: number) => (kind === 'testcase' ? `TC${String(highest + n).padStart(3, '0')}` : String(highest + n)) }
  }

  const append = (templates: { values: string[]; source: number | null; extra: string[] }[]) => {
    setRows((all) => {
      const id = nextId(all)
      return [...all, ...templates.map((t, n) => {
        const values = [...t.values]
        if (id) values[id.index] = id.value(n + 1)
        return makeRow(values, null, t.extra, t.source)
      })]
    })
    // new rows go to the end of the file, so show them there
    window.setTimeout(() => grid.current?.ensureIndexVisible(grid.current.getDisplayedRowCount() - 1, 'bottom'), 50)
  }

  const addRow = () => {
    const values = header.map(() => '')
    if (kind === 'context') {
      if (column('pharmcode') >= 0) values[column('pharmcode')] = file.path.split('/').pop()!.replace('_context.txt', '')
      if (column('sequence') >= 0) values[column('sequence')] = '0'
    }
    append([{ values, source: null, extra: mapColumns.map(() => '') }])
  }

  const duplicate = () => {
    append(selected().map((r) => ({ values: r.values, source: r.original ?? r.source, extra: r.extra })))
    grid.current?.deselectAll()
  }

  const remove = () => {
    const keys = new Set(selected().map((r) => r.key))
    confirm('Delete rows', `Delete ${keys.size} row(s)? Nothing changes in the file until you save.`, 'Delete', () => {
      setRows((all) => all.filter((r) => !keys.has(r.key)))
      grid.current?.deselectAll()
    })
  }

  const recount = () => {
    if (!grid.current) return
    setShown(grid.current.getDisplayedRowCount())
    setTicked(selected().length)
  }

  // --- columns
  const columns: ColDef<Row>[] = useMemo(() => [
    ...mapColumns.map((c, i): ColDef<Row> => ({
      colId: `m${i}`, headerName: `case ${c.name}`, pinned: c.name === 'TCID' ? 'left' : undefined,
      width: WIDTHS[c.name] ?? 140, headerClass: 'map-column', cellClass: 'map-column',
      valueGetter: (p) => p.data?.extra[i] ?? '',
    })),
    ...columnIds.map((id, i): ColDef<Row> => {
      const name = header[i] ?? `(extra ${i - header.length + 1})`
      const options: Option[] | undefined = file.options?.[name]
      return {
        colId: id,
        headerName: name,
        headerTooltip: name,
        pinned: PINNED[kind]?.includes(name) ? 'left' : undefined,
        width: WIDTHS[name] ?? 160,
        editable,
        valueGetter: (p) => p.data?.values[i] ?? '',
        valueSetter: (p) => {
          setValue(new Set([p.data.key]), i, String(p.newValue ?? ''))
          return true
        },
        ...(options && {
          cellEditor: SelectEditor,
          cellEditorParams: { options, blankLabel: OPTIONAL.includes(name) ? '(blank)' : undefined },
          cellEditorPopup: true,
          cellEditorPopupPosition: 'over' as const,
        }),
        cellClassRules: {
          'cell-changed': (p) => !!p.data && p.data.original !== null && (p.data.values[i] ?? '') !== (p.data.saved[i] ?? ''),
          'cell-new': (p) => p.data?.original === null,
        },
        tooltipValueGetter: (p) => String(p.value ?? ''),
      }
    }),
  ], [file])

  return (
    <Stack gap="sm">
      {file.reason && <Alert color="yellow">{file.reason}</Alert>}
      {kind === 'metadata' && (
        <Alert>
          Metadata is edited on the Mapping tab.{' '}
          <Link to={`${base}/mapping?file=${enc(file.path.split('/').pop()!)}`}>Edit in Mapping</Link>
        </Alert>
      )}
      {kind === 'map' && <Alert>This map is updated automatically when its validation data is edited.</Alert>}
      {editable && kind === 'output' && (
        <Text size="xs" c="dimmed">Edited files are not checked against the metadata again.</Text>
      )}
      {editable && kind === 'testcase' && (
        <Text size="xs" c="dimmed">
          For a new case, put the value to test in the rule (for example: value 'ABC'); otherwise the AI service chooses one.
          Regenerating test cases replaces your edits.
        </Text>
      )}
      {editable && kind === 'context' && (
        <Text size="xs" c="dimmed">Rebuilding the context replaces your edits.</Text>
      )}

      <Group justify="space-between">
        <Group gap="xs">
          {editable && (
            <>
              <Button size="xs" variant="light" onClick={addRow}>Add row</Button>
              <Button size="xs" variant="light" disabled={!ticked} onClick={() => setBulk(true)}>Set column value</Button>
              <Button size="xs" variant="light" disabled={!ticked} onClick={duplicate}>Duplicate</Button>
              <Button size="xs" variant="light" color="red" disabled={!ticked} onClick={remove}>Delete</Button>
            </>
          )}
          <Button size="xs" variant="subtle" onClick={() => grid.current?.setFilterModel(null)}>Clear filters</Button>
        </Group>
        <Group gap="xs">
          <Button size="xs" variant="default" component="a" href={`/api${base}/download?path=${enc(params.get('path')!)}`}>Download</Button>
          {editable && (
            <>
              <Button size="xs" variant="default" disabled={!dirty}
                onClick={() => { setRows(initial); grid.current?.deselectAll() }}>Discard</Button>
              {kind === 'output' && (
                <Button size="xs" variant="light" disabled={!dirty} loading={save.isPending && save.variables === 'copy'}
                  onClick={() => save.mutate('copy')}>Save as copy</Button>
              )}
              <Button size="xs" disabled={!dirty} loading={save.isPending && save.variables === 'overwrite'}
                onClick={() => save.mutate('overwrite')}>Save</Button>
            </>
          )}
        </Group>
      </Group>
      <Text size="sm" c="dimmed">
        {shown} of {rows.length} row(s) shown{editable ? `, ${ticked} ticked` : ''}
        {changes ? ` · unsaved: ${edited.length} edited, ${added.length} added, ${deleted.length} deleted` : ''}
      </Text>

      <div style={{ height: '62vh' }}>
        <AgGridReact<Row>
          theme={themeQuartz}
          rowData={rows}
          columnDefs={columns}
          getRowId={(p) => String(p.data.key)}
          enableFilterHandlers
          defaultColDef={{ resizable: true, sortable: true, filter: tickFilter }}
          rowSelection={editable ? { mode: 'multiRow', selectAll: 'filtered' } : undefined}
          selectionColumnDef={{ pinned: 'left' }}
          onGridReady={(e) => { grid.current = e.api }}
          onSelectionChanged={recount}
          onModelUpdated={recount}
          stopEditingWhenCellsLoseFocus
          tooltipShowDelay={400}
        />
      </div>

      {bulk && (
        <BulkValue header={header} options={file.options} count={ticked} onClose={() => setBulk(false)}
          onApply={(index, value) => { setValue(new Set(selected().map((r) => r.key)), index, value); setBulk(false) }} />
      )}
    </Stack>
  )
}

function BulkValue({ header, options, count, onApply, onClose }: {
  header: string[]
  options?: Record<string, Option[]>
  count: number
  onApply: (index: number, value: string) => void
  onClose: () => void
}) {
  const [name, setName] = useState<string | null>(null)
  const [value, setValue] = useState('')
  const choices = name ? options?.[name] : undefined
  return (
    <Modal opened onClose={onClose} title={`Set a value on ${count} row(s)`}>
      <form onSubmit={(e) => { e.preventDefault(); if (name) onApply(header.indexOf(name), value) }}>
        <Stack>
          <Select label="Column" searchable data={header.filter((h) => h !== 'TCID' && h !== 'id')} value={name}
            onChange={(v) => { setName(v); setValue('') }} data-autofocus />
          {choices ? (
            <Select label="New value" searchable limit={200} data={choices} value={value || null} onChange={(v) => setValue(v ?? '')} />
          ) : (
            <TextInput label="New value" description="Leave empty to blank the column" value={value}
              onChange={(e) => setValue(e.target.value)} />
          )}
          <Button type="submit" disabled={!name}>Apply</Button>
        </Stack>
      </form>
    </Modal>
  )
}
