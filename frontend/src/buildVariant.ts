export const IS_COMMUNITY_BUILD =
  (import.meta.env.VITE_WORKFLOW_VARIANT ?? 'community') === 'community';
