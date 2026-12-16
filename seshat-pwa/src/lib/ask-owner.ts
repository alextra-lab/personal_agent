/**
 * The question card of the `ask_owner` tool (FRE-1874).
 *
 * The gateway sends the questions as the arguments of a `tool_approval_request` for the tool
 * `ask_owner`. The owner's answers go back in an `APPROVAL_DECISION` with `decision: 'approve'`
 * and `answers`, one `{selected, other}` object for each question, in order.
 */

import type { AskOwnerQuestion, QuestionAnswer } from '@/lib/types';

/** The tool whose approval request is a question card. */
export const ASK_OWNER_TOOL = 'ask_owner';

/** The longest free text for one question. The gateway cuts a longer text at the same length. */
export const MAX_OTHER_CHARS = 1000;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Read the questions out of the arguments of an approval request.
 *
 * Returns `null` when the arguments are not a question set, so the caller falls back to the
 * plain approval card, which shows the arguments as they are.
 */
export function parseAskOwnerQuestions(args: unknown): AskOwnerQuestion[] | null {
  if (!isRecord(args) || !Array.isArray(args.questions) || args.questions.length === 0) {
    return null;
  }
  const questions: AskOwnerQuestion[] = [];
  for (const raw of args.questions) {
    if (!isRecord(raw) || typeof raw.text !== 'string' || !Array.isArray(raw.choices)) return null;
    const choices: AskOwnerQuestion['choices'] = [];
    for (const choice of raw.choices) {
      if (!isRecord(choice) || typeof choice.label !== 'string') return null;
      choices.push({
        label: choice.label,
        ...(typeof choice.description === 'string' ? { description: choice.description } : {}),
      });
    }
    if (choices.length === 0) return null;
    questions.push({ text: raw.text, choices, multi_select: raw.multi_select === true });
  }
  return questions;
}

/** Whether a question has an answer: a chosen label, or text in the Other field. */
export function isAnswered(answer: QuestionAnswer): boolean {
  return answer.selected.length > 0 || (answer.other ?? '').trim() !== '';
}

/**
 * Write the answers as a chat message. The card sends it when the owner answers after the
 * question timed out: the turn is over then, so a new turn carries the answers.
 *
 * The message holds the owner's words only, keyed by question number. It never repeats the
 * question text: the model wrote that text, and a user message is read as the owner's own
 * statement (FRE-1303).
 */
export function formatAnswersAsMessage(answers: readonly QuestionAnswer[]): string {
  const lines = answers.map((answer, index) => {
    const parts = [...answer.selected];
    const other = (answer.other ?? '').trim();
    if (other !== '') parts.push(other);
    return `${index + 1}) ${parts.length > 0 ? parts.join('; ') : '(no answer)'}`;
  });
  return `Answers to your questions:\n${lines.join('\n')}`;
}
