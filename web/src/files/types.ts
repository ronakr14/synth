import type { Option } from '../grid/SelectEditor'

export interface FileEntry { name: string; path: string; size: number; modified: string }

export type FileKind = 'config' | 'output' | 'map' | 'testcase' | 'context' | 'metadata' | 'other'

export interface FileData {
  path: string
  kind: FileKind
  version: string
  editable: boolean
  reason: string | null
  text?: string
  header: string[]
  rows: string[][]
  total: number
  options?: Record<string, Option[]>
  sequences?: Record<string, string>
  map?: { header: string[]; rows: string[][] } | null
}

export type SaveMode = 'overwrite' | 'copy'
