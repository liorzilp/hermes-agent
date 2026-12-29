import { normalizeChoices, RECOMMENDED_LABEL } from '@/store/clarify'

import { parseMaybeObject } from '../tool/fallback-model/format'

export interface ClarifyArgs {
  questions?: { question: string; choices?: string[] | null; multiSelect?: boolean }[]
}

function stringField(row: Record<string, unknown>, key: string): string | undefined {
  const value = row[key]

  return typeof value === 'string' ? value : undefined
}

export function readClarifyArgs(args: unknown): ClarifyArgs {
  const row = parseMaybeObject(args)

  if (!Array.isArray(row.questions)) {
    return {}
  }

  // Entries are normalized leniently here (qid comes from the gateway request, not args).
  const questions = row.questions
    .map(entry => {
      const item = parseMaybeObject(entry)
      const text = stringField(item, 'question')

      if (!text) {
        return null
      }

      const itemChoices = normalizeChoices(item.choices)

      return {
        choices: itemChoices.length > 0 ? itemChoices : null,
        multiSelect: item.multi_select === true && itemChoices.length > 0,
        question: text
      }
    })
    .filter((entry): entry is NonNullable<typeof entry> => entry !== null)

  return questions.length > 0 ? { questions } : {}
}

export interface ClarifyResponse {
  question?: string
  answer?: string | string[]
  /** The options as the live card showed them, the agent's preferred one labelled. */
  choices: string[]
  unanswered: boolean
}

/**
 * The card's display copy travels in `choices_shown` (prose copy: masked secrets,
 * escaped control bytes, the recommended option labelled). Results stored before
 * that field existed keep only the raw options, so rebuild what the live card
 * labelled — the first of two or more (`tools/clarify_tool.py::mark_recommended`)
 * — and never promote a later option when the filter drops the first one.
 */
function labelRecommended(choices: unknown): string[] {
  const offered = Array.isArray(choices)
    ? choices.filter((choice): choice is string => typeof choice === 'string' && choice.trim().length > 0)
    : []
  const kept = normalizeChoices(offered)

  if (kept.length === 0 || offered.length < 2 || kept[0] !== offered[0]) {
    return kept
  }

  const first = kept[0].trim()
  const has = first.toLowerCase().endsWith(RECOMMENDED_LABEL.toLowerCase())
  const bare = has ? first.slice(0, -RECOMMENDED_LABEL.length).trim() : first

  return [`${bare} ${RECOMMENDED_LABEL}`, ...kept.slice(1)]
}

function shownChoices(item: Record<string, unknown>): string[] {
  return Array.isArray(item.choices_shown)
    ? normalizeChoices(item.choices_shown)
    : labelRecommended(item.choices_offered)
}

/** Parse clarify tool JSON (`responses` array). */
export function readClarifyResult(result: unknown): { outcome?: string; responses: ClarifyResponse[] } {
  const row = parseMaybeObject(result)

  if (!Array.isArray(row.responses)) {
    return { responses: [] }
  }

  const outcome = typeof row.outcome === 'string' ? row.outcome : undefined

  const responses = row.responses.map((entry): ClarifyResponse => {
    const item = parseMaybeObject(entry)
    const answer = item.user_response

    return {
      answer: Array.isArray(answer) ? answer.map(String) : typeof answer === 'string' ? answer : undefined,
      choices: shownChoices(item),
      question: stringField(item, 'question'),
      unanswered: item.status === 'unanswered'
    }
  })

  return { outcome, responses }
}
