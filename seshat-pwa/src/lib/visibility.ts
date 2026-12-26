/**
 * The value of a conversation (FRE-674): who may find what Seshat remembers from it.
 *
 * `private` is the default. `group` lets every signed-in user find the memory (search and
 * recall). The conversation itself stays in its owner's list. The server stores the value with
 * the first message and never changes it.
 */

export type ConversationVisibility = 'private' | 'group';

/** The two values, in display order. */
export const VISIBILITY_VALUES: readonly ConversationVisibility[] = ['private', 'group'];

/** The value of a new conversation. */
export const DEFAULT_VISIBILITY: ConversationVisibility = 'private';

export const VISIBILITY_NAMES: Record<ConversationVisibility, string> = {
  private: 'Private',
  group: 'Group',
};

/** The one line under the control while Group is chosen. */
export const GROUP_HINT =
  "Every signed-in user can find what Seshat remembers from this conversation. The conversation itself stays in your list only.";

/**
 * Read a value from the server. An old server, or an old conversation, sends none: Private.
 * Anything else that is not `group` is Private too, as on the server.
 */
export function parseVisibility(value: unknown): ConversationVisibility {
  return value === 'group' ? 'group' : 'private';
}
