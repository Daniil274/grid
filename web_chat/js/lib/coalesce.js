/**
 * One request at a time, with the calls that arrive while it runs merged.
 *
 * The chat list is refreshed from many places - the page boots, a chat opens,
 * a turn starts, a message is deleted - and each of them asks for the same
 * list. A page load that fired a dozen of those made a dozen identical
 * requests, and on the server every one of them costs a full catalog read
 * (perf bead prj-fd2a1edf-5d). So a call that lands while a request is in
 * flight does not start another one: it waits for that request to settle and
 * then makes exactly one more.
 *
 * That extra call is deliberate, not waste. The request on the wire may have
 * left before a mutation (a delete, a new chat) or before a restart, so simply
 * joining it would swallow the refresh that mutation asked for - the rail
 * would show the old list until something else happened to refresh it. One
 * follow-up per burst keeps the change visible at the price of a second
 * request, instead of one request per caller.
 *
 * Answers also cannot land out of order: the next request starts only after
 * the previous answer was applied or failed, so an older list never paints
 * over a newer one.
 *
 * @template T
 * @param {() => Promise<T>} fetch the request
 * @param {object} [options]
 * @param {(value: T) => void} [options.apply] what to do with a fresh answer
 * @param {(error: unknown) => void} [options.onError] report a failed request
 *   (when missing, the failure rejects the caller instead)
 * @param {() => unknown} [options.scope] the access area the answer belongs to
 *   (the signed-in user, say). An answer whose scope changed while it was on
 *   the wire is dropped: it describes another screen's data.
 * @returns {() => Promise<T | undefined>} a refresh caller; its promise
 *   settles no earlier than an answer requested at or after it
 */
export function createCoalescedRefresh(fetch, { apply, onError, scope } = {}) {
  /** @type {Promise<unknown> | null} */
  let inFlight = null;
  /** The one follow-up shared by every call that arrived during `inFlight`. */
  let queued = null;

  function run() {
    if (inFlight) {
      if (!queued) {
        const after = () => {
          queued = null;
          return run();
        };
        queued = inFlight.then(after, after);
      }
      return queued;
    }
    const token = scope ? scope() : undefined;
    const promise = (async () => {
      try {
        const value = await fetch();
        // The account (or other access area) changed under the request: this
        // answer is not the one the screen asked for.
        if (scope && scope() !== token) return undefined;
        return apply ? apply(value) : value;
      } catch (error) {
        if (onError) {
          onError(error);
          return undefined;
        }
        throw error;
      } finally {
        if (inFlight === promise) inFlight = null;
      }
    })();
    inFlight = promise;
    return promise;
  }

  return run;
}
