import { apiFetch } from '@/api/client';
import { RATING_CHANGE_ERROR_TYPE } from './useRatingChangeConfirm';

export interface ConsumeOptions {
  /** Sends confirm_rating_change=true, the retry after a rating-change 409
   *  (see useRatingChangeConfirm). */
  confirmRatingChange?: boolean;
  /** Sends delete_media=true|false: the delete-confirm checkbox's choice for
   *  this delete only. It rides on the confirmed DELETE itself, so nothing is
   *  persisted if the user cancels a later prompt. Omitted, the bundle's own
   *  delete_media_override (else the global setting) applies. */
  deleteMedia?: boolean;
  /** The caller wraps this consume in useRatingChangeConfirm, which shows its
   *  own dialog for the rating-change 409, so the generic error toast is
   *  suppressed for that one error. Every other error still toasts. */
  ratingChangeHandled?: boolean;
}

/** Body of a game or app delete, undefined for every other (204) delete. */
export type DeleteResult = { skipped_file_count?: number } | undefined;

/** One plain line for the toast when a delete left files on disk, else null. */
export function skippedFilesNotice(result: DeleteResult): string | null {
  const count = result?.skipped_file_count ?? 0;
  if (count <= 0) return null;
  return `${count} ${count === 1 ? 'file was' : 'files were'} left on disk because ${
    count === 1 ? 'it is' : 'they are'
  } outside the library or still used elsewhere.`;
}

export function useConfirmToken() {
  /** The delete token is bound to the delete_media choice, so pass the same
   *  `deleteMedia` here that `consume` will send. */
  async function issue(
    confirmUrl: string,
    options: { deleteMedia?: boolean } = {},
  ): Promise<string> {
    const query = options.deleteMedia === undefined ? '' : `?delete_media=${options.deleteMedia}`;
    const { confirmation_token } = await apiFetch<{ confirmation_token: string }>(
      `${confirmUrl}${query}`,
      { method: 'POST' },
    );
    return confirmation_token;
  }

  async function consume(
    deleteUrl: string,
    token: string,
    options: ConsumeOptions = {},
  ): Promise<DeleteResult> {
    const confirmParam = options.confirmRatingChange ? '&confirm_rating_change=true' : '';
    const deleteMediaParam =
      options.deleteMedia === undefined
        ? ''
        : `&delete_media=${options.deleteMedia ? 'true' : 'false'}`;
    return apiFetch<DeleteResult>(
      `${deleteUrl}?confirmation_token=${encodeURIComponent(token)}${confirmParam}${deleteMediaParam}`,
      {
        method: 'DELETE',
        ...(options.ratingChangeHandled ? { quietErrorTypes: [RATING_CHANGE_ERROR_TYPE] } : {}),
      },
    );
  }

  return { issue, consume };
}
