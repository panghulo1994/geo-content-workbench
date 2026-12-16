/** Normalize the knowledge API response to the document list used by views. */
export function normalizeKbDocs<T>(response: unknown): T[] {
  if (Array.isArray(response)) return response;
  if (response && typeof response === 'object' && 'docs' in response) {
    return Array.isArray(response.docs) ? response.docs : [];
  }
  return [];
}
