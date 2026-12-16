import { requestJson } from './request';

export const initSession = () => requestJson('/api/session');

export const signInLocal = (token: string) => requestJson('/api/session', {
  headers: { 'X-API-Token': token },
  redirect: 'error',
});

export const verifySession = () => requestJson('/api/services');
