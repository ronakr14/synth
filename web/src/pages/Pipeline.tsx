import { Alert, Button, Card, Group, Stack, Text, Title } from '@mantine/core'
import { useState } from 'react'
import { Link } from 'react-router-dom'

import { RunModal, type Command } from '../RunModal'
import type { Step } from '../types'
import { StateBadge } from '../ui'
import { useClient } from './ClientPage'

const ABOUT: Record<Step['key'], string> = {
  setup: 'Requirement workbooks, sheets and the files to produce.',
  discover: 'Products and patient journeys from the main requirement.',
  metadata: 'Field definitions from the inbound requirement, matched to master data.',
  testcase: 'Validation cases used to create invalid test data.',
  generate: 'The synthetic files.',
}

export function Pipeline() {
  const { base, pipeline } = useClient()
  const [command, setCommand] = useState<Command | null>(null)
  const next = pipeline.steps.find((s) => s.state !== 'done')

  return (
    <Stack maw={900}>
      {!next && <Alert color="green">Everything is up to date. Download the results from the Generated files tab.</Alert>}
      {pipeline.steps.map((step, i) => {
        const busy = step.state === 'running' || step.state === 'queued'
        return (
          <Card key={step.key} withBorder style={step === next ? { borderColor: 'var(--mantine-color-blue-5)' } : undefined}>
            <Group justify="space-between" wrap="nowrap">
              <div>
                <Group gap="sm">
                  <Title order={4}>{i + 1}. {step.title}</Title>
                  <StateBadge state={step.state} />
                </Group>
                <Text size="sm" c="dimmed">{ABOUT[step.key]}</Text>
                <Text size="sm" mt={4}>{step.detail}</Text>
              </div>
              <Group wrap="nowrap">
                {step.run_id && (
                  <Button component={Link} to={`${base}/runs/${step.run_id}`} variant="subtle">View run</Button>
                )}
                {step.key === 'metadata' && step.state === 'needs_review' && (
                  <Button component={Link} to={`${base}/mapping?filter=review`} color="yellow">Review</Button>
                )}
                {step.key === 'generate' && step.state === 'done' && (
                  <Button component={Link} to={`${base}/generated`} variant="light">Generated files</Button>
                )}
                {step.key === 'setup' ? (
                  <Button component={Link} to={`${base}/setup`} variant={step === next ? 'filled' : 'light'}>
                    {step.state === 'done' ? 'Edit' : 'Set up'}
                  </Button>
                ) : (
                  <Button onClick={() => setCommand(step.key as Command)} disabled={busy || step.state === 'blocked'}
                    variant={step === next ? 'filled' : 'light'}>
                    {['done', 'needs_review', 'stale'].includes(step.state) ? 'Run again' : 'Run'}
                  </Button>
                )}
              </Group>
            </Group>
          </Card>
        )
      })}
      {command && <RunModal command={command} onClose={() => setCommand(null)} />}
    </Stack>
  )
}
