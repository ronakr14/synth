import { Accordion, Alert, Button, Checkbox, Modal, Radio, Select, Stack, Text } from '@mantine/core'
import { useMutation } from '@tanstack/react-query'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { api, queryClient, showError } from './api'
import { useClient } from './pages/ClientPage'
import type { RunOptions, Target } from './types'

export type Command = 'discover' | 'metadata' | 'testcase' | 'generate'

const TITLES: Record<Command, string> = {
  discover: 'Discover products and patient journeys',
  metadata: 'Build metadata and map fields',
  testcase: 'Build test cases',
  generate: 'Generate files',
}

const unique = (values: string[]) => [...new Set(values)]

function defaults(command: Command, targets: Target[]): RunOptions {
  // testcase requires a product and a file type
  if (command === 'testcase') {
    const first = targets.find((t) => t.has_metadata) ?? targets[0]
    return { product: first?.product ?? null, filetype: first?.filetype ?? null }
  }
  return {}
}

export function RunModal({ command, onClose }: { command: Command; onClose: () => void }) {
  const { client, base, pipeline } = useClient()
  const navigate = useNavigate()
  const [options, setOptions] = useState<RunOptions>(() => defaults(command, pipeline.targets))
  const set = (key: string, value: boolean | string | null) => setOptions((o) => ({ ...o, [key]: value }))

  const start = useMutation({
    mutationFn: () => api<{ id: number }>(`${base}/runs`, 'POST', { command, options }),
    onSuccess: ({ id }) => {
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      onClose()
      navigate(`${base}/runs/${id}`)
    },
    onError: showError,
  })

  const check = (key: string, label: string, description?: string) => (
    <Checkbox label={label} description={description} checked={options[key] === true}
      onChange={(e) => set(key, e.currentTarget.checked)} />
  )

  const select = (key: 'product' | 'filetype' | 'pharmcode', label: string, required = false) => (
    <Select label={label} placeholder={required ? 'Choose' : 'All'} clearable={!required} withAsterisk={required}
      data={unique(pipeline.targets.map((t) => t[key]))} value={(options[key] as string) ?? null}
      onChange={(v) => set(key, v)} />
  )

  const overwrite = options.force || options.product_force || options.status_force
  const blocked = command === 'testcase' && !(options.product && options.filetype)

  return (
    <Modal opened onClose={onClose} title={TITLES[command]} size="lg">
      <Stack>
        {command === 'discover' && (
          <Text size="sm">Reads the main requirement and fills in products and patient journeys. Data that already exists is kept.</Text>
        )}
        {command !== 'discover' && (
          <>
            {select('product', 'Product', command === 'testcase')}
            {select('filetype', 'File type', command === 'testcase')}
            {select('pharmcode', 'Pharmacy code')}
          </>
        )}
        {command === 'generate' && (
          <Radio.Group label="What to generate" value={(options.testcase as string) ?? 'valid'}
            onChange={(v) => set('testcase', v === 'valid' ? null : v)}>
            <Stack gap="xs" mt="xs">
              <Radio value="valid" label="Valid data" description="One row per patient journey step" />
              <Radio value="validation" label="Validation test data" description="One invalid or boundary row per test case (needs test cases)" />
              <Radio value="schema" label="Layout violations" description="Five files with one structural error each (needs test cases)" />
            </Stack>
          </Radio.Group>
        )}
        {command !== 'generate' && (
          <Accordion variant="contained">
            <Accordion.Item value="advanced">
              <Accordion.Control>Advanced</Accordion.Control>
              <Accordion.Panel>
                <Stack gap="sm">
                  {command === 'discover' && (
                    <>
                      <Text size="sm" c="dimmed">With nothing ticked, both products and journeys run.</Text>
                      {check('product', 'Products only')}
                      {check('status', 'Journeys only')}
                      {check('product_force', 'Regenerate products', 'Replaces existing product discovery')}
                      {check('status_force', 'Regenerate journeys', 'Replaces the journey file')}
                      {check('code', 'Write status codes instead of names', 'Applies to journeys')}
                    </>
                  )}
                  {command === 'metadata' && (
                    <>
                      {check('map', 'Only run field mapping', 'Fills blank mappings on existing metadata')}
                      {check('force', options.map ? 'Remap every field' : 'Regenerate existing files')}
                    </>
                  )}
                  {command === 'testcase' && check('force', 'Regenerate existing test cases')}
                </Stack>
              </Accordion.Panel>
            </Accordion.Item>
          </Accordion>
        )}
        {overwrite && (
          <Alert color="orange" title="This overwrites existing work">
            Manual edits to the affected files will be lost.
          </Alert>
        )}
        <Button onClick={() => start.mutate()} loading={start.isPending} disabled={blocked}>Start</Button>
      </Stack>
    </Modal>
  )
}
