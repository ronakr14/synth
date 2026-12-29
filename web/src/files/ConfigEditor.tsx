import { Button, Group, Stack, Text, Textarea } from '@mantine/core'
import { useMutation } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router-dom'

import { api, enc, queryClient, showError, showSaved } from '../api'
import { useClient } from '../pages/ClientPage'
import { useUnsavedGuard } from '../ui'
import type { FileData } from './types'

export function ConfigEditor({ file, reload }: { file: FileData; reload: () => void }) {
  const { client, base } = useClient()
  const [text, setText] = useState(file.text ?? '')
  const dirty = text !== file.text
  useUnsavedGuard(dirty, ['path'])

  const save = useMutation({
    mutationFn: () => api(`${base}/file`, 'PUT', { path: file.path, version: file.version, text }),
    onSuccess: () => {
      showSaved('config.yaml saved')
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      queryClient.invalidateQueries({ queryKey: ['files', base] })
      reload()
    },
    onError: showError,
  })

  return (
    <Stack gap="sm">
      <Group justify="space-between">
        <Text size="sm" c="dimmed">
          Edit the text directly, or use the <Link to={`${base}/setup`}>Setup form</Link> (which drops comments).
        </Text>
        <Group>
          <Button variant="default" component="a" href={`/api${base}/download?path=${enc(file.path)}`}>Download</Button>
          <Button variant="default" disabled={!dirty} onClick={() => setText(file.text ?? '')}>Discard</Button>
          <Button disabled={!dirty} loading={save.isPending} onClick={() => save.mutate()}>Save</Button>
        </Group>
      </Group>
      <Textarea aria-label="config.yaml" value={text} onChange={(e) => setText(e.target.value)} autosize minRows={20}
        maxRows={32} spellCheck={false} styles={{ input: { fontFamily: 'Consolas, ui-monospace, monospace' } }} />
    </Stack>
  )
}
