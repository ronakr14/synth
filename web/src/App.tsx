import { Anchor, AppShell, Button, Card, Center, Group, PasswordInput, Stack, Text, TextInput, Title } from '@mantine/core'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useState, type FormEvent } from 'react'
import { Link, Outlet } from 'react-router-dom'

import { api, ApiError, queryClient, showError } from './api'
import type { Me } from './types'
import { Pending } from './ui'

function Login() {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const login = useMutation({
    mutationFn: () => api<Me>('/login', 'POST', { username, password }),
    onSuccess: (me) => queryClient.setQueryData(['me'], me),
    onError: showError,
  })
  const submit = (e: FormEvent) => {
    e.preventDefault()
    login.mutate()
  }
  return (
    <Center h="100vh">
      <Card withBorder w={340} p="xl">
        <form onSubmit={submit}>
          <Stack>
            <Title order={2}>Synth</Title>
            <TextInput label="Username" value={username} onChange={(e) => setUsername(e.target.value)} autoFocus required />
            <PasswordInput label="Password" value={password} onChange={(e) => setPassword(e.target.value)} required />
            <Button type="submit" loading={login.isPending}>Sign in</Button>
          </Stack>
        </form>
      </Card>
    </Center>
  )
}

export function App() {
  const me = useQuery({
    queryKey: ['me'],
    queryFn: () => api<Me>('/me').catch((e) => {
      if (e instanceof ApiError && e.status === 401) return null
      throw e
    }),
  })
  if (me.data === undefined) return <Pending error={me.error} />
  if (me.data === null) return <Login />

  const signOut = async () => {
    await api('/logout', 'POST').catch(showError)
    queryClient.clear()
    window.location.assign('/')
  }

  return (
    <AppShell header={{ height: 52 }} padding="md">
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between">
          <Group gap="xl">
            <Anchor component={Link} to="/" fw={700} size="lg" underline="never">Synth</Anchor>
            <Anchor component={Link} to="/">Clients</Anchor>
            {me.data.is_admin && <Anchor component={Link} to="/users">Users</Anchor>}
          </Group>
          <Group>
            <Text size="sm" c="dimmed">{me.data.username}</Text>
            <Button variant="subtle" size="compact-sm" onClick={signOut}>Sign out</Button>
          </Group>
        </Group>
      </AppShell.Header>
      <AppShell.Main>
        <Outlet />
      </AppShell.Main>
    </AppShell>
  )
}
