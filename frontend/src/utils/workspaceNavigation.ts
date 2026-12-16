// Keep supported workbench views explicit and reject arbitrary view names.
export const workspaceViews = [
  'tasks', 'history', 'geo_cockpit', 'geo_diagnosis', 'geo_advanced', 'geo_directory', 'geo_upgrade',
  'geo_sync', 'geo_models', 'geo_keywords', 'geo_manage', 'geo_evidence',
  'geo_evidence_review', 'geo_evidence_graph', 'geo_evidence_manage',
  'geo_indexing', 'geo_indexing_checks', 'geo_indexing_retest', 'geo_indexing_reports',
  'geo_publish', 'knowledge', 'analytics', 'analytics_comments', 'analytics_analysis',
  'agents', 'rules', 'activity', 'accounts', 'settings', 'settings_models', 'settings_nodes',
] as const;

export type WorkspaceView = typeof workspaceViews[number];

export function isWorkspaceView(value: string | null): value is WorkspaceView {
  return value !== null && (workspaceViews as readonly string[]).includes(value);
}

export function readWorkspaceView(search: string): WorkspaceView {
  const value = new URLSearchParams(search).get('view');
  return isWorkspaceView(value) ? value : 'tasks';
}

export function workspaceViewUrl(href: string, view: WorkspaceView): string {
  const url = new URL(href);
  url.searchParams.set('view', view);
  return `${url.pathname}${url.search}${url.hash}`;
}
