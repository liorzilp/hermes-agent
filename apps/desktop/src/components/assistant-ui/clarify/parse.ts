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
 * The result's `choices_offered` is the display copy the card showed (masked
 * secrets, escaped control bytes, the first option of two or more labelled), and
 * the top-level `choices_display` flag marks that meaning. A result stored
 * without the flag lists no options rather than echo raw text the live card hid.
 * Only the first offered option is the recommendation: canonicalize its label
 * however the model spelled it so `ChoiceLabel` emphasizes it; every other
 * option keeps its shown text.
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
function shownChoices(item: Record<string, unknown>, display: boolean): string[] {
  if (!display || !Array.isArray(item.choices_offered)) {
    return []
  }

  const raw = item.choices_offered
  const offered = raw.filter((choice): choice is string => typeof choice === 'string' && choice.trim().length > 0)
  const kept = normalizeChoices(offered)
  const recommended = offered.length >= 2 && typeof raw[0] === 'string' && kept[0] === raw[0]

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
  const display = row.choices_display === true

  const responses = row.responses.map((entry): ClarifyResponse => {
    const item = parseMaybeObject(entry)
    const answer = item.user_response

    return {
      answer: Array.isArray(answer) ? answer.map(String) : typeof answer === 'string' ? answer : undefined,
      choices: shownChoices(item, display),
      question: stringField(item, 'question'),
      unanswered: item.status === 'unanswered'
    }
  })

  return { outcome, responses, truncated: row.truncated === true }
}
