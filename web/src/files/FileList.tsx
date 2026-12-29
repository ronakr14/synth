import { Anchor, Button, Card, Group, ScrollArea, Stack, Text, Title, UnstyledButton } from '@mantine/core'
import { useMutation } from '@tanstack/react-query'
import { useState } from 'react'

import { api, enc, queryClient, showError, showSaved } from '../api'
import { useClient } from '../pages/ClientPage'
import { confirm } from '../ui'
import type { FileEntry } from './types'

const FOLDERS: [string, string][] = [
  ['config', 'Config'], ['output', 'Generated files'], ['testcase', 'Test cases'], ['context', 'Context'],
  ['metadata/inbound', 'Metadata'],
]

export function FileList({ files, selected, onSelect }: {
  files: Record<string, FileEntry[]>
  selected: string | null
  onSelect: (path: string) => void
}) {
  const { base } = useClient()
  const [version, setVersion] = useState(0)
  const rebuild = useMutation({
    mutationFn: () => api(`${base}/context/rebuild`, 'POST'),
    onSuccess: () => {
      showSaved('Context rebuilt')
      setVersion((v) => v + 1)
      queryClient.invalidateQueries({ queryKey: ['files', base] })
      queryClient.invalidateQueries({ queryKey: ['file', base] })
    },
    onError: showError,
  })

  return (
    <Stack key={version} gap="xs">
      {FOLDERS.map(([folder, title]) => (
        <Card withBorder key={folder} p="xs">
          <Group justify="space-between" mb={4}>
            <Title order={6}>{title}</Title>
            {folder !== 'config' && files[folder]?.length > 0 && (
              <Anchor size="xs" href={`/api${base}/zip?folder=${enc(folder)}`}>Download all</Anchor>
            )}
          </Group>
          <ScrollArea.Autosize mah={220}>
            {!files[folder]?.length && <Text size="sm" c="dimmed">Nothing yet</Text>}
            {files[folder]?.map((f) => (
              <UnstyledButton key={f.path} display="block" py={3} w="100%" onClick={() => onSelect(f.path)}>
                <Text size="xs" fw={selected === f.path ? 700 : 400} c={selected === f.path ? 'blue' : undefined}
                  style={{ wordBreak: 'break-all' }}>{f.name}</Text>
                <Text size="xs" c="dimmed">{new Date(f.modified).toLocaleString()}</Text>
              </UnstyledButton>
            ))}
          </ScrollArea.Autosize>
          {folder === 'context' && (
            <Button size="xs" variant="default" mt={4} fullWidth loading={rebuild.isPending}
              onClick={() => confirm('Rebuild context files',
                'Every context file is replaced, including your edits, and the run counter restarts, so transaction ids from earlier runs can repeat.',
                'Rebuild', () => rebuild.mutate())}>
              Rebuild context
            </Button>
          )}
        </Card>
      ))}
    </Stack>
  )
}
