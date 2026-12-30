import '@mantine/core/styles.css'
import '@mantine/notifications/styles.css'
import './styles.css'

import { MantineProvider } from '@mantine/core'
import { ModalsProvider } from '@mantine/modals'
import { Notifications } from '@mantine/notifications'
import { QueryClientProvider } from '@tanstack/react-query'
import { AllCommunityModule, ModuleRegistry } from 'ag-grid-community'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, Navigate, RouterProvider } from 'react-router-dom'

import { queryClient } from './api'
import { App } from './App'
import { ClientPage } from './pages/ClientPage'
import { Clients } from './pages/Clients'
import { DataEditor } from './pages/DataEditor'
import { Files } from './pages/Files'
import { Generated } from './pages/Generated'
import { Mapping } from './pages/Mapping'
import { Pipeline } from './pages/Pipeline'
import { RunDetail, RunList } from './pages/Runs'
import { Setup } from './pages/Setup'
import { Users } from './pages/Users'

ModuleRegistry.registerModules([AllCommunityModule])

const router = createBrowserRouter([
  {
    element: <App />,
    children: [
      { path: '/', element: <Clients /> },
      { path: '/users', element: <Users /> },
      {
        path: '/clients/:client',
        element: <ClientPage />,
        children: [
          { index: true, element: <Pipeline /> },
          { path: 'setup', element: <Setup /> },
          { path: 'mapping', element: <Mapping /> },
          { path: 'data', element: <DataEditor /> },
          { path: 'files', element: <Files /> },
          { path: 'runs', element: <RunList /> },
          { path: 'generated', element: <Generated /> },
          { path: 'runs/:runId', element: <RunDetail /> },
        ],
      },
      { path: '*', element: <Navigate to="/" replace /> },
    ],
  },
])

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <MantineProvider defaultColorScheme="light">
        <ModalsProvider>
          <Notifications />
          <RouterProvider router={router} />
        </ModalsProvider>
      </MantineProvider>
    </QueryClientProvider>
  </StrictMode>,
)
