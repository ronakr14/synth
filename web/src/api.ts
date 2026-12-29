import { notifications } from '@mantine/notifications'
import { QueryClient } from '@tanstack/react-query'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
})

export async function api<T>(url: string, method = 'GET', body?: unknown): Promise<T> {
  const form = body instanceof FormData
  const response = await fetch(`/api${url}`, {
    method,
    headers: { 'X-Synth': '1', ...(body && !form ? { 'Content-Type': 'application/json' } : {}) },
    body: form ? body : body ? JSON.stringify(body) : undefined,
  })
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    const detail = typeof data?.detail === 'string' ? data.detail : `Request failed (${response.status})`
    // the session ended: show the sign-in screen
    if (response.status === 401 && url !== '/login') queryClient.setQueryData(['me'], null)
    throw new ApiError(response.status, detail)
  }
  return response.json() as Promise<T>
}

export function showError(error: unknown) {
  notifications.show({ color: 'red', title: 'That did not work', message: (error as Error).message, autoClose: 8000 })
}

export function showSaved(message: string) {
  notifications.show({ color: 'green', message })
}

export const enc = encodeURIComponent
