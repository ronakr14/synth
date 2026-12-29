import { Button, Checkbox, Group, Modal, PasswordInput, Stack, Table, Text, TextInput, Title } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useState, type FormEvent } from 'react'

import { api, showError, showSaved } from '../api'
import { Pending } from '../ui'

interface UserRow { id: number; username: string; is_admin: boolean; active: boolean }

export function Users() {
  const users = useQuery({ queryKey: ['users'], queryFn: () => api<UserRow[]>('/users') })
  const [form, setForm] = useState({ username: '', password: '', is_admin: false })
  const [reset, setReset] = useState<UserRow | null>(null)
  const [newPassword, setNewPassword] = useState('')

  const create = useMutation({
    mutationFn: () => api('/users', 'POST', form),
    onSuccess: () => {
      setForm({ username: '', password: '', is_admin: false })
      showSaved('User added')
      users.refetch()
    },
    onError: showError,
  })
  const change = useMutation({
    mutationFn: ({ id, ...body }: { id: number; active?: boolean; password?: string }) => api(`/users/${id}`, 'PATCH', body),
    onSuccess: () => {
      setReset(null)
      setNewPassword('')
      showSaved('User updated')
      users.refetch()
    },
    onError: showError,
  })

  if (!users.data) return <Pending error={users.error} />
  const submit = (e: FormEvent) => {
    e.preventDefault()
    create.mutate()
  }
  return (
    <Stack maw={800}>
      <Title order={2}>Users</Title>
      <Table>
        <Table.Thead><Table.Tr><Table.Th>Username</Table.Th><Table.Th>Role</Table.Th><Table.Th>Status</Table.Th><Table.Th /></Table.Tr></Table.Thead>
        <Table.Tbody>
          {users.data.map((u) => (
            <Table.Tr key={u.id}>
              <Table.Td>{u.username}</Table.Td>
              <Table.Td>{u.is_admin ? 'Administrator' : 'User'}</Table.Td>
              <Table.Td><Text c={u.active ? undefined : 'dimmed'}>{u.active ? 'Active' : 'Disabled'}</Text></Table.Td>
              <Table.Td>
                <Group justify="flex-end">
                  <Button size="xs" variant="default" onClick={() => setReset(u)}>Reset password</Button>
                  <Button size="xs" variant="light" color={u.active ? 'red' : 'green'} onClick={() => change.mutate({ id: u.id, active: !u.active })}>
                    {u.active ? 'Disable' : 'Enable'}
                  </Button>
                </Group>
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      <form onSubmit={submit}>
        <Group align="flex-end">
          <TextInput label="Username" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} required />
          <PasswordInput label="Password (10+ characters)" w={240} value={form.password} minLength={10}
            onChange={(e) => setForm({ ...form, password: e.target.value })} required />
          <Checkbox label="Administrator" mb={8} checked={form.is_admin} onChange={(e) => setForm({ ...form, is_admin: e.currentTarget.checked })} />
          <Button type="submit" loading={create.isPending}>Add user</Button>
        </Group>
      </form>
      <Modal opened={!!reset} onClose={() => setReset(null)} title={`New password for ${reset?.username}`}>
        <form onSubmit={(e) => { e.preventDefault(); change.mutate({ id: reset!.id, password: newPassword }) }}>
          <Stack>
            <PasswordInput label="Password (10+ characters)" minLength={10} value={newPassword} onChange={(e) => setNewPassword(e.target.value)} required />
            <Button type="submit">Set password</Button>
          </Stack>
        </form>
      </Modal>
    </Stack>
  )
}
