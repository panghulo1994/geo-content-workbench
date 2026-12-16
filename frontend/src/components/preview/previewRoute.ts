export function isAiNativePreview(search: string): boolean {
  return new URLSearchParams(search).get('preview') === 'ai-native';
}
