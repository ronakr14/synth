import { Alert, Button, Group, Stack, Tabs, Title } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Outlet, useLocation, useNavigate, useOutletContext, useParams } from 'react-router-dom'

import { api, enc, queryClient, showError, showSaved } from '../api'
import type { PipelineData } from '../types'
import { Pending } from '../ui'

interface Context {
  client: string
  /** URL of the client's API, e.g. /clients/acme */
  base: string
  pipeline: PipelineData
}

export const useClient = () => useOutletContext<Context>()

const TABS = [
  ['', 'Pipeline'], ['setup', 'Setup'], ['mapping', 'Mapping'], ['data', 'Master data'], ['files', 'Files'], ['runs', 'Runs'], ['generated', 'Generated files'],
]

export function ClientPage() {
  const client = useParams().client!
  const base = `/clients/${enc(client)}`
  const navigate = useNavigate()
  const tab = useLocation().pathname.split('/')[3] ?? ''
  const pipeline = useQuery({
    queryKey: ['pipeline', client],
    queryFn: () => api<PipelineData>(base),
    refetchInterval: (q) => (q.state.data?.steps.some((s) => s.state === 'running' || s.state === 'queued') ? 2000 : 15000),
  })

  const refresh = useMutation({
    mutationFn: () => api(`${base}/refresh`, 'POST'),
    onSuccess: async () => {
      await queryClient.invalidateQueries()
      showSaved('Loaded the latest files from Confluence')
    },
    onError: showError,
  })

  if (!pipeline.data) return <Pending error={pipeline.error} />
  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>{client}</Title>
        {pipeline.data.confluence && (
          <Button variant="default" loading={refresh.isPending} onClick={() => refresh.mutate()}>Refresh from Confluence</Button>
        )}
      </Group>
      {pipeline.data.conflicts.length > 0 && (
        <Alert color="red" title="Changed both in Confluence and on the server">
          {pipeline.data.conflicts.join(', ')}. An administrator must run &quot;synth sync -c {client}&quot; with
          --keep-local or --keep-confluence before these can be saved.
        </Alert>
      )}
      <Tabs value={tab || 'pipeline'} onChange={(v) => navigate(v === 'pipeline' ? base : `${base}/${v}`)}>
        <Tabs.List>
          {TABS.map(([path, label]) => <Tabs.Tab key={path} value={path || 'pipeline'}>{label}</Tabs.Tab>)}
        </Tabs.List>
      </Tabs>
      {/* keyed so that no page state carries over from one client to another */}
      <Outlet key={client} context={{ client, base, pipeline: pipeline.data } satisfies Context} />
    </Stack>
  )
}
