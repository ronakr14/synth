import { Button, Checkbox, Group, ScrollArea, Stack, Text, TextInput } from '@mantine/core'
import type { DoesFilterPassParams, IRowNode } from 'ag-grid-community'
import type { CustomFilterDisplayProps } from 'ag-grid-react'
import { useState } from 'react'

/** The values left ticked; no model means the column is not filtered. */
export interface TickModel {
  values: string[]
}

/**
 * Rows may carry `filterValue` to be filtered on their saved value, so a row does not vanish while it is being
 * edited. It returns null for rows that must always show (new ones).
 */
interface Filterable {
  filterValue?: (column: string) => string | null
}

const MAX_LISTED = 500

function filterText(node: IRowNode, column: string, getValue: (node: IRowNode) => unknown): string | null {
  const data = node.data as Filterable | undefined
  return data?.filterValue ? data.filterValue(column) : String(getValue(node) ?? '')
}

function doesFilterPass({ node, model, handlerParams }: DoesFilterPassParams<unknown, unknown, TickModel>) {
  const value = filterText(node, handlerParams.column.getColId(), handlerParams.getValue)
  return value === null || model.values.includes(value)
}

/** Excel-style list of the column's values with a tick box each. */
function TickList({ api, column, getValue, model, onModelChange }: CustomFilterDisplayProps<unknown, unknown, TickModel>) {
  const [search, setSearch] = useState('')
  const distinct = new Set<string>()
  api.forEachNode((node) => {
    const value = filterText(node, column.getColId(), getValue)
    if (value !== null) distinct.add(value)
  })
  const all = [...distinct].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }))
  const matches = all.filter((v) => v.toLowerCase().includes(search.toLowerCase()))
  const ticked = new Set(model ? model.values : all)

  const apply = (next: Set<string>) =>
    onModelChange(all.every((v) => next.has(v)) ? null : { values: [...next] })
  const set = (values: string[], on: boolean) => {
    const next = new Set(ticked)
    values.forEach((v) => (on ? next.add(v) : next.delete(v)))
    apply(next)
  }

  return (
    <Stack gap={6} p="xs" w={260}>
      <TextInput size="xs" placeholder="Search values" aria-label="Search values" value={search} autoFocus
        onChange={(e) => setSearch(e.target.value)} />
      <Group gap="xs">
        <Button size="compact-xs" variant="light" onClick={() => set(matches, true)}>Tick all</Button>
        <Button size="compact-xs" variant="light" onClick={() => set(matches, false)}>Untick all</Button>
        {/* shows just what the search found */}
        {search && <Button size="compact-xs" onClick={() => apply(new Set(matches))}>Only these</Button>}
      </Group>
      <ScrollArea.Autosize mah={240}>
        <Stack gap={4}>
          {matches.slice(0, MAX_LISTED).map((value) => (
            <Checkbox key={value} size="xs" label={value === '' ? '(blank)' : value} checked={ticked.has(value)}
              onChange={(e) => set([value], e.currentTarget.checked)} />
          ))}
        </Stack>
      </ScrollArea.Autosize>
      {matches.length > MAX_LISTED && <Text size="xs" c="dimmed">{matches.length - MAX_LISTED} more: search to narrow</Text>}
      {!matches.length && <Text size="xs" c="dimmed">No matching values</Text>}
    </Stack>
  )
}

/** Use as `defaultColDef.filter` together with the grid option `enableFilterHandlers`. */
export const tickFilter = { component: TickList, doesFilterPass }
