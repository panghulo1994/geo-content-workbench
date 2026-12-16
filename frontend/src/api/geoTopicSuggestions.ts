import { useEffect, useLayoutEffect, useMemo, useRef, useSyncExternalStore } from 'react';
import { fetcher } from './fetcher';
import { createGeoTopicSuggestions } from '../utils/geoTopicSuggestions';

export function useGeoTopicSuggestions(projectId: number | null, onPendingChange?: (pending: boolean) => void) {
  const store = useMemo(() => createGeoTopicSuggestions(projectId, fetcher), [projectId]);
  const pendingCallback = useRef(onPendingChange);
  pendingCallback.current = onPendingChange;
  const state = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
  // Invalidate replies during the commit that switches project or unmounts,
  // before a pending promise can apply a selection to the previous project.
  useLayoutEffect(() => {
    // Notify synchronously with store changes, including before React rerenders.
    const notifyPending = () => pendingCallback.current?.(store.getSnapshot().pendingId !== null);
    const unsubscribe = store.subscribe(notifyPending);
    notifyPending();
    return () => {
      unsubscribe();
      store.dispose();
      pendingCallback.current?.(false);
    };
  }, [store]);
  useEffect(() => {
    void store.refresh();
  }, [store]);
  return { ...state, refresh: store.refresh, loadMore: store.loadMore, choose: store.choose, cancel: store.cancel };
}
