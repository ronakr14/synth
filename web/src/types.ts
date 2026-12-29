export interface Me {
  username: string
  is_admin: boolean
}

export type StepState =
  | 'done' | 'not_started' | 'needs_review' | 'stale' | 'failed' | 'blocked' | 'queued' | 'running'

export interface Step {
  key: 'setup' | 'discover' | 'metadata' | 'testcase' | 'generate'
  title: string
  state: StepState
  detail: string
  run_id?: number
}

export interface Target {
  product: string
  filetype: string
  pharmcode: string
  sheet: string
  label: string
  has_metadata: boolean
  has_testcases: boolean
  fields: number
  review: number
  mapped: number
  error: string | null
}

export interface PipelineData {
  client: string
  steps: Step[]
  targets: Target[]
  pharmcodes: string[]
  /** true when the client's files are stored in Confluence */
  confluence: boolean
  /** files changed both in Confluence and on the server */
  conflicts: string[]
}

export type RunStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface Run {
  id: number
  client: string
  command: string
  args: string[]
  status: RunStatus
  username: string
  created: string
  started: string | null
  finished: string | null
  errors?: { message: string; hint: string | null }[]
}

export type RunOptions = Record<string, boolean | string | null>
