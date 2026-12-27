// ABOUTME: Gives keyboard focus a place to resume after a request fails, when disabling its button dropped the focus.
// ABOUTME: Leaves the focus alone when the user has moved it to another control in the meantime.
import { useEffect, type RefObject } from 'react'

/**
 * Focuses `target` each time a new `failure` arrives, unless something else
 * holds the focus. A button disabled for the length of its request loses the
 * focus to the page body, and enabling it again does not give it back.
 */
export function useFocusAfterFailure(target: RefObject<HTMLElement | null>, failure: Error | null) {
  useEffect(() => {
    if (failure === null || document.activeElement !== document.body) return
    // The failed control was in view when it was used. Scrolling back to it
    // would pull a reader away from wherever they have gone since.
    target.current?.focus({ preventScroll: true })
  }, [target, failure])
}
