import { Button, Flex, Stack, Text } from '@mantine/core'
import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { api, enc } from '../api'
import { ConfigEditor } from '../files/ConfigEditor'
import { FileList } from '../files/FileList'
import { TableEditor } from '../files/TableEditor'
import type { FileData, FileEntry } from '../files/types'
import { Pending } from '../ui'
import { useClient } from './ClientPage'

export function Files() {
  const { base } = useClient()
  const [params, setParams] = useSearchParams()
  const [listOpen, setListOpen] = useState(true)
  const files = useQuery({ queryKey: ['files', base], queryFn: () => api<Record<string, FileEntry[]>>(`${base}/files`) })
  const selected = params.get('path')

  if (!files.data) return <Pending error={files.error} />
  return (
    <Flex gap="md" align="flex-start">
      {listOpen && (
        <div style={{ width: 260, flexShrink: 0 }}>
          <FileList files={files.data} selected={selected} onSelect={(path) => setParams({ path })} />
        </div>
      )}
      <Stack gap="xs" style={{ flex: 1, minWidth: 0 }}>
        <Button size="compact-xs" variant="subtle" w="fit-content" onClick={() => setListOpen(!listOpen)}>
          {listOpen ? '« Hide file list' : '» Show file list'}
        </Button>
        {selected ? <OpenFile key={selected} path={selected} /> : <Text c="dimmed">Select a file to view or edit it.</Text>}
      </Stack>
    </Flex>
  )
}

export function OpenFile({ path }: { path: string }) {
  const { base } = useClient()
  const file = useQuery({
    queryKey: ['file', base, path],
    queryFn: () => api<FileData>(`${base}/file?path=${enc(path)}`),
    gcTime: 0,
  })
  if (!file.data) return <Pending error={file.error} />
  // a new version of the file means a fresh editor
  const Editor = file.data.kind === 'config' ? ConfigEditor : TableEditor
  return <Editor key={file.data.version} file={file.data} reload={() => file.refetch()} />
}
