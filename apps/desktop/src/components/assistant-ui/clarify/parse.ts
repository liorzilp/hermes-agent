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
  /** False for a row after a sequential card stopped asking. */
  presented: boolean
  unanswered: boolean
}

/**
 * The card's display copy travels beside the raw echo: `question_shown` is the
 * prose question, `choices_shown` the prose options with the first of two or
 * more labelled. A stored row without `choices_shown` lists no options rather
 * than echo raw text the live card hid. Only the first offered option is the
 * recommendation: canonicalize its label however the model spelled it so
 * `ChoiceLabel` emphasizes it; every other option keeps its shown text.
 */
function canonicalLabel(choice: string): string {
  const trimmed = choice.trimEnd()

  if (!trimmed.toLowerCase().endsWith(RECOMMENDED_LABEL.toLowerCase())) {
    return choice
  }

  const bare = trimmed.slice(0, -RECOMMENDED_LABEL.length).trimEnd()

  return bare ? `${bare} ${RECOMMENDED_LABEL}` : RECOMMENDED_LABEL
}

/**
 * A sequential gateway card stops at the first unanswered question, so rows
 * after it (``presented: false``) were never put in front of the user; their
 * display copy still describes what was offered.
 */
function shownChoices(item: Record<string, unknown>): string[] {
  if (!Array.isArray(item.choices_shown)) {
    if (item.choices_shown_same !== true || !Array.isArray(item.choices_offered)) {
      return []
    }

    const raw = item.choices_offered
    const offered = normalizeChoices(raw.filter((choice): choice is string => typeof choice === 'string' && choice.trim().length > 0))
    const recommended = offered.length >= 2 && typeof raw[0] === 'string' && offered[0] === raw[0]

    return offered.map((choice, index) => {
      if (!recommended || index !== 0) {
        return choice
      }

      return choice.toLowerCase().endsWith(RECOMMENDED_LABEL.toLowerCase())
        ? canonicalLabel(choice)
        : canonicalLabel(`${choice} ${RECOMMENDED_LABEL}`)
    })
  }

  const raw = item.choices_shown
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

  const responses = row.responses.map((entry): ClarifyResponse => {
    const item = parseMaybeObject(entry)
    const answer = item.user_response

    return {
      answer: Array.isArray(answer)
        ? answer.filter((value): value is string => typeof value === 'string')
        : typeof answer === 'string'
          ? answer
          : undefined,
      choices: shownChoices(item),
      presented: item.presented !== false,
      question: stringField(item, 'question_shown') ?? stringField(item, 'question'),
      unanswered: item.status === 'unanswered'
    }
  })

  return { outcome, responses, truncated: row.truncated === true }
}
