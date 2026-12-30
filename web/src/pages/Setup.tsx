import { ActionIcon, Alert, Button, Card, FileButton, Group, Select, Stack, Stepper, Table, TagsInput, Text, TextInput, Title } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router-dom'

import { api, queryClient, showError, showSaved } from '../api'
import { Pending, useUnsavedGuard } from '../ui'
import { useClient } from './ClientPage'

type Kind = 'main' | 'ib' | 'ob'

interface Entry { product: string; filetype: string; pharmcode: string; sheet: string }

interface Config {
  version: string | null
  main_requirement: string
  ib_requirement: string
  ob_requirement: string
  product_details_sheet: string
  status_map_sheet: string
  sp_pharmcodes: string[]
  ib: Entry[]
  sheets: Record<Kind, string[]>
  /** workbooks already stored for this client */
  workbooks: { path: string; sheets: string[] }[]
}

const WORKBOOKS: [Kind, keyof Config, string, string][] = [
  ['main', 'main_requirement', 'Main requirement', 'Product details and the status map'],
  ['ib', 'ib_requirement', 'Inbound requirement', 'Field layouts of the files you receive'],
  ['ob', 'ob_requirement', 'Outbound requirement', 'Optional: outbound is not supported yet'],
]
const FILETYPES = ['sp_status', 'control_totals', 'inventory', 'sp_dispense', 'hub_status', 'hub_dispense', 'spp', 'hub']
const STEPS = ['Workbooks', 'Sheets', 'Pharmacies and files', 'Review']

export function Setup() {
  const { base } = useClient()
  const config = useQuery({ queryKey: ['config', base], queryFn: () => api<Config>(`${base}/config`), gcTime: 0 })
  if (!config.data) return <Pending error={config.error} />
  return <SetupForm initial={config.data} />
}

function SetupForm({ initial }: { initial: Config }) {
  const { client, base } = useClient()
  const [form, setForm] = useState(initial)
  const [dirty, setDirty] = useState(false)
  const [step, setStep] = useState(0)
  useUnsavedGuard(dirty)

  const update = (patch: Partial<Config>) => {
    setForm((f) => ({ ...f, ...patch }))
    setDirty(true)
  }
  const setEntry = (i: number, patch: Partial<Entry>) =>
    update({ ib: form.ib.map((e, n) => (n === i ? { ...e, ...patch } : e)) })

  const upload = useMutation({
    mutationFn: ({ kind, file }: { kind: Kind; file: File }) => {
      const data = new FormData()
      data.append('file', file)
      return api<{ path: string; sheets: string[] }>(`${base}/requirements/${kind}`, 'POST', data).then((r) => ({ kind, ...r }))
    },
    onSuccess: ({ kind, path, sheets }) => {
      setForm((f) => ({
        ...f,
        [`${kind}_requirement`]: path,
        sheets: { ...f.sheets, [kind]: sheets },
        workbooks: [...f.workbooks.filter((w) => w.path !== path), { path, sheets }],
      }))
      setDirty(true)
    },
    onError: showError,
  })

  const save = useMutation({
    mutationFn: () => api<{ version: string }>(`${base}/config`, 'PUT', form),
    onSuccess: ({ version }) => {
      setForm((f) => ({ ...f, version }))
      setDirty(false)
      queryClient.invalidateQueries({ queryKey: ['pipeline', client] })
      showSaved('Setup saved')
    },
    onError: showError,
  })

  const choose = (kind: Kind, path: string) => {
    const found = form.workbooks.find((w) => w.path === path)
    if (found) update({ [`${kind}_requirement`]: path, sheets: { ...form.sheets, [kind]: found.sheets } })
  }

  const sheetSelect = (label: string, value: string, sheets: string[], onChange: (v: string) => void) => (
    <Select label={label} searchable placeholder={sheets.length ? 'Choose a sheet' : 'Upload the workbook first'}
      // keep a configured name selectable even when the workbook spells it differently
      data={[...new Set([...sheets, ...(value ? [value] : [])])]} value={value || null} onChange={(v) => onChange(v ?? '')} />
  )

  const problems = [
    !form.main_requirement && 'Main requirement workbook is missing (needed by Discover).',
    (!form.product_details_sheet || !form.status_map_sheet) && 'Product details or status map sheet is not chosen.',
    !form.sp_pharmcodes.length && 'No pharmacy codes.',
    !form.ib_requirement && 'Inbound requirement workbook is missing (needed by Metadata).',
    !form.ib.length && 'No inbound files listed.',
  ].filter(Boolean) as string[]

  return (
    <Stack maw={900}>
      <Stepper active={step} onStepClick={setStep} size="sm">
        {STEPS.map((label) => <Stepper.Step key={label} label={label} />)}
      </Stepper>

      {step === 0 && WORKBOOKS.map(([kind, key, title, about]) => (
        <Card withBorder key={kind}>
          <Group justify="space-between">
            <div>
              <Title order={5}>{title}</Title>
              <Text size="sm" c="dimmed">{about}</Text>
              <Text size="sm">{(form[key] as string).split(/[\\/]/).pop() || 'No file yet'}</Text>
            </div>
            {form.workbooks.length > 0 && (
              <Select aria-label={`${title} workbook`} placeholder="Use an existing workbook" searchable
                data={form.workbooks.map((w) => ({ value: w.path, label: w.path.split('/').pop()! }))}
                value={form.workbooks.some((w) => w.path === form[key]) ? (form[key] as string) : null}
                onChange={(v) => v && choose(kind, v)} />
            )}
            <FileButton accept=".xlsx" onChange={(file) => file && upload.mutate({ kind, file })}>
              {(props) => (
                <Button {...props} variant="light" loading={upload.isPending && upload.variables?.kind === kind}>
                  {form[key] ? 'Replace' : 'Upload .xlsx'}
                </Button>
              )}
            </FileButton>
          </Group>
        </Card>
      ))}

      {step === 1 && (
        <>
          {sheetSelect('Product details sheet', form.product_details_sheet, form.sheets.main, (v) => update({ product_details_sheet: v }))}
          {sheetSelect('Status map sheet', form.status_map_sheet, form.sheets.main, (v) => update({ status_map_sheet: v }))}
        </>
      )}

      {step === 2 && (
        <>
          <TagsInput label="Specialty pharmacy codes" description="Type a code and press Enter. Must match the column names in the status map."
            value={form.sp_pharmcodes} onChange={(v) => update({ sp_pharmcodes: [...new Set(v.map((c) => c.trim().toUpperCase()))] })} />
          <Title order={5}>Inbound files</Title>
          <Table>
            <Table.Thead>
              <Table.Tr><Table.Th>Product</Table.Th><Table.Th>File type</Table.Th><Table.Th>Pharmacy</Table.Th><Table.Th>Sheet</Table.Th><Table.Th /></Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {form.ib.map((e, i) => (
                <Table.Tr key={i}>
                  <Table.Td><TextInput aria-label="Product" value={e.product} onChange={(ev) => setEntry(i, { product: ev.target.value })} /></Table.Td>
                  <Table.Td>
                    <Select aria-label="File type" data={[...new Set([...FILETYPES, e.filetype].filter(Boolean))]} value={e.filetype || null}
                      onChange={(v) => setEntry(i, { filetype: v ?? '' })} />
                  </Table.Td>
                  <Table.Td>
                    <Select aria-label="Pharmacy" data={[...new Set([...form.sp_pharmcodes, e.pharmcode].filter(Boolean))]} value={e.pharmcode || null}
                      onChange={(v) => setEntry(i, { pharmcode: v ?? '' })} />
                  </Table.Td>
                  <Table.Td>{sheetSelect('', e.sheet, form.sheets.ib, (v) => setEntry(i, { sheet: v }))}</Table.Td>
                  <Table.Td>
                    <ActionIcon variant="subtle" color="red" aria-label="Remove row" onClick={() => update({ ib: form.ib.filter((_, n) => n !== i) })}>✕</ActionIcon>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
          <Button variant="light" w={160} onClick={() => update({
            ib: [...form.ib, { product: form.ib.at(-1)?.product ?? '', filetype: 'sp_status', pharmcode: '', sheet: '' }],
          })}>Add file</Button>
        </>
      )}

      {step === 3 && (
        <>
          {problems.length > 0 ? (
            <Alert color="yellow" title="You can save now and finish later">
              {problems.map((p) => <Text size="sm" key={p}>{p}</Text>)}
            </Alert>
          ) : <Alert color="green">Everything needed is filled in.</Alert>}
          <Text size="sm">{form.sp_pharmcodes.length} pharmacy code(s), {form.ib.length} inbound file(s).</Text>
        </>
      )}

      <Group justify="space-between">
        <Button variant="default" disabled={step === 0} onClick={() => setStep(step - 1)}>Back</Button>
        <Group>
          <Button variant={step === 3 ? 'filled' : 'light'} onClick={() => save.mutate()} disabled={!dirty} loading={save.isPending}>Save</Button>
          {step < 3 && <Button onClick={() => setStep(step + 1)}>Next</Button>}
          {step === 3 && !dirty && <Button component={Link} to={base}>Go to pipeline</Button>}
        </Group>
      </Group>
    </Stack>
  )
}
