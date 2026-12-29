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
 * escaped control bytes, the recommended option labelled). A result stored
 * without it lists no options rather than echo raw text the live card hid.
 * Only the first offered option is the recommendation (`mark_recommended`, first
 * of two or more): canonicalize its label however the model spelled it so
 * `ChoiceLabel` emphasizes it, leave every other option's text as shown, and add
 * no emphasis when the filtered-out first option was the recommended one.
 */
function canonicalLabel(choice: string): string {
  const trimmed = choice.trimEnd()

  if (!trimmed.toLowerCase().endsWith(RECOMMENDED_LABEL.toLowerCase())) {
    return choice
  }

  return `${trimmed.slice(0, -RECOMMENDED_LABEL.length).trimEnd()} ${RECOMMENDED_LABEL}`
}

/**
 * A gateway batch card stops at the first unanswered question, so rows after it
 * were never presented; their display copy still describes what was offered.
 */
function shownChoices(item: Record<string, unknown>): string[] {
  if (!Array.isArray(item.choices_shown)) {
    return []
  }

  const offered = item.choices_shown.filter(
    (choice): choice is string => typeof choice === 'string' && choice.trim().length > 0
  )

  const kept = normalizeChoices(offered)
  const recommended = offered.length >= 2 && typeof item.choices_shown[0] === 'string' && kept[0] === item.choices_shown[0]

  return kept.map((choice, index) => (recommended && index === 0 ? canonicalLabel(choice) : choice))
}

/** Parse clarify tool JSON (`responses` array). */
export function readClarifyResult(result: unknown): {
  outcome?: string
  responses: ClarifyResponse[]
  truncated: boolean
} {
  const row = parseMaybeObject(result)

  if (!Array.isArray(row.responses)) {
    return { responses: [], truncated: row.truncated === true }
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

  return { outcome, responses, truncated: row.truncated === true }
}
