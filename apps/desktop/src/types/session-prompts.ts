// Canonical shared-gateway live prompt shapes carried on a session resume
// (`SessionResumeResult.prompts` / `.pending_clarify`); split out of
// `hermes.ts` to keep that module under its line cap.

export interface SessionResumePrompt {
  kind?: string
  prompt_id?: string
  request_id?: string
  execution_generation?: number
  question?: string
  choices?: string[]
  multi_select?: boolean
  timeout_s?: number
  command?: string
  description?: string
}

/** The canonical clarify prompt a resume consumer reads (kind-projected from `prompts`;
 *  `request_id` mirrors `prompt_id`). */
export interface SessionPendingClarify {
  kind?: string
  prompt_id?: string
  request_id?: string
  execution_generation?: number
  question?: string
  choices?: string[]
  multi_select?: boolean
  timeout_s?: number
}
