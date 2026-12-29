import { Select } from '@mantine/core'
import type { CustomCellEditorProps } from 'ag-grid-react'

export interface Option {
  value: string
  label: string
}

// Mantine treats an empty string as "nothing selected", so a blank choice needs its own value
const NONE = '(none)'

/** Searchable dropdown cell editor. `blankLabel` adds a choice that clears the cell. */
export function SelectEditor({ value, onValueChange, stopEditing, options, blankLabel, column }:
  CustomCellEditorProps & { options: Option[]; blankLabel?: string }) {
  const data = blankLabel ? [{ value: NONE, label: blankLabel }, ...options] : options
  return (
    <Select
      w={320}
      aria-label={column.getColDef().headerName}
      placeholder="Type to search"
      searchable
      autoFocus
      defaultDropdownOpened
      allowDeselect={false}
      maxDropdownHeight={300}
      limit={200}
      comboboxProps={{ withinPortal: false }}
      nothingFoundMessage="No match"
      data={data}
      value={value || (blankLabel ? NONE : null)}
      onFocus={(e) => e.currentTarget.select()}
      onChange={(next) => {
        onValueChange(next === NONE || next === null ? '' : next)
        // let the grid receive the value before it closes the editor
        window.setTimeout(() => stopEditing(), 0)
      }}
    />
  )
}
