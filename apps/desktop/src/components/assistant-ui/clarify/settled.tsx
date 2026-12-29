'use client'

import type { ToolCallMessagePartProps } from '@assistant-ui/react'

import { ToolFallback } from '@/components/assistant-ui/tool/fallback'
import { useI18n } from '@/i18n'
import { CircleLetterA, MessageQuestion } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { bareChoice } from '@/store/clarify'

import { ChoiceLabel, letterFor } from './core/choice-row'
import { ClarifyLine, ClarifyShell } from './core/shell'
import { readClarifyResult } from './parse'

const answerText = (answer: string | string[] | undefined) => (Array.isArray(answer) ? answer.join(', ') : (answer ?? ''))

/** Settled batch card: every question with its locked (or absent) answer. */
export function ClarifyToolSettled(props: ToolCallMessagePartProps) {
  const { t } = useI18n()
  const copy = t.assistant.clarify
  const { truncated, outcome, responses } = readClarifyResult(props.result)
  // Skip (the card's or the composer's) and a stopped turn both end the batch
  // as `cancelled`: the user chose not to answer, so it reads as skipped.
  const cancelled = outcome === 'cancelled'

  if (responses.length === 0) {
    return <ToolFallback {...props} />
  }

  // Only a card that was put in front of the user and then waited out lists its options;
  // `undelivered` means no surface ever got the question.
  const deliveredOutcome = !cancelled && outcome !== 'undelivered'
  const showsOptions =
    deliveredOutcome &&
    responses.some(row => !answerText(row.answer).trim() && row.unanswered && row.presented && row.choices.length > 0)

  return (
    <ClarifyShell className="my-1.5 grid gap-2.5" data-clarify-settled="">
      {responses.map((row, index) => {
        const answer = answerText(row.answer)
        const blank = !answer.trim()
        const unanswered = blank && row.unanswered && !cancelled
        const listed = unanswered && row.presented && deliveredOutcome

        return (
          <div className="grid gap-1" key={`${index}-${row.question ?? ''}`}>
            {row.question ? (
              <ClarifyLine icon={MessageQuestion}>
                <span className="whitespace-pre-wrap font-medium leading-(--conversation-line-height)">
                  {row.question}
                </span>
              </ClarifyLine>
            ) : null}
            <ClarifyLine icon={CircleLetterA}>
              <p
                className={cn(
                  'whitespace-pre-wrap leading-(--conversation-line-height)',
                  blank ? 'italic text-(--ui-text-tertiary)' : 'text-(--ui-text-secondary)'
                )}
                data-clarify-answer=""
              >
                {unanswered ? copy.noAnswer : blank ? copy.skipped : answer}
              </p>
            </ClarifyLine>
            {/* Nobody picked, so the options and the recommendation stay readable. Plain text: the wait is over. */}
            {listed && row.choices.length > 0 ? (
              <ol className="grid gap-1 text-(--ui-text-secondary)" data-clarify-offered="">
                {row.choices.map((choice, choiceIndex) => (
                  <li
                    className={cn('flex items-start gap-2', bareChoice(choice) !== choice && 'text-(--ui-text-primary)')}
                    key={`${choiceIndex}-${choice}`}
                  >
                    <span className="text-(--ui-text-tertiary)">{letterFor(choiceIndex)}.</span>
                    <span className="min-w-0 flex-1 whitespace-pre-wrap wrap-anywhere">
                      <ChoiceLabel choice={choice} />
                    </span>
                  </li>
                ))}
              </ol>
            ) : null}
          </div>
        )
      })}
      {truncated && showsOptions ? (
        <p className="text-(--ui-text-tertiary)" data-clarify-truncated="">
          {copy.shortened}
        </p>
      ) : null}
    </ClarifyShell>
  )
}
