export type CitationBodyTarget = {projectId:number; sourceId:number} | {projectId:number; profileId:string; windowId:string; baselineSnapshotId:string; sourceIndex:number};
const integer = (value:number, min=1) => { if (!Number.isSafeInteger(value) || value < min) throw new Error('正文来源标识无效'); return value; };
const textId = (value:string) => { if (typeof value !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value)) throw new Error('正文来源标识无效'); return encodeURIComponent(value); };
export function citationBodyPath(target:CitationBodyTarget,snapshot?:number,offset=0):string {
  const prefix = `/api/geo/projects/${integer(target.projectId)}`;
  const path = 'sourceId' in target ? `${prefix}/citation-sources/${integer(target.sourceId)}/body`
    : `${prefix}/industry-baseline/windows/${textId(target.windowId)}/snapshots/${textId(target.baselineSnapshotId)}/sources/${integer(target.sourceIndex,0)}/body`;
  const query = 'sourceId' in target ? [] : [`profile_id=${textId(target.profileId)}`];
  if (snapshot !== undefined) query.push(`body_snapshot_id=${integer(snapshot)}`, `offset=${integer(offset,0)}`, 'limit=5000');
  return query.length ? `${path}?${query.join('&')}` : path;
}
export interface BodyPage {
  status:string;body_snapshot_id:number|null;body_text:string;offset:number;total_length:number;next_offset:number|null;
  content_sha256:string|null;raw_sha256?:string|null;completeness?:string|null;fetch_status?:string|null;error_reason?:string|null;fetched_at?:string|null;
  source?:{title?:string;url?:string};article?:{title?:string;article_identity?:string;title_source?:string;content_kind?:string;canonical_url?:string};
}
export interface BodyAssembly { snapshotId:number;sha256:string;totalLength:number;text:string;nextOffset:number|null; }
export function appendBodyPage(previous:BodyAssembly|null,page:BodyPage):BodyAssembly {
  if (!page.body_snapshot_id || !page.content_sha256 || !/^[a-f0-9]{64}$/.test(page.content_sha256)) throw new Error('正文快照缺少存证信息');
  const expected = previous ? previous.nextOffset : 0;
  const end = page.offset + [...page.body_text].length;
  if (page.offset !== expected || !Number.isSafeInteger(page.total_length) || page.total_length < end
    || (previous && (page.body_snapshot_id !== previous.snapshotId || page.content_sha256 !== previous.sha256 || page.total_length !== previous.totalLength))
    || (page.next_offset === null ? end !== page.total_length : page.next_offset !== end || end <= page.offset || end >= page.total_length)) {
    throw new Error('正文分页身份或长度不一致，请关闭后重新读取');
  }
  return {snapshotId:page.body_snapshot_id,sha256:page.content_sha256,totalLength:page.total_length,text:(previous?.text || '')+page.body_text,nextOffset:page.next_offset};
}
export function bodyStatusLabel(status:string):string {
  return ({available:'已采存正文',partial:'已保存受限片段，完整性不足',blocked:'平台限制，未取得完整正文',missing:'未取得正文',uncollected:'尚未采存正文',pending:'等待增量采存',outside_increment:'未进入本次增量范围',disabled:'采存未启用',paused:'采存已暂停',unsupported:'该来源不支持正文采存',unavailable:'正文暂不可读',integrity_error:'正文存证校验失败',offline:'本机助手离线，正文暂不可读'} as Record<string,string>)[status] || '正文状态待核实';
}
export function bodyReadErrorLabel(error:unknown):string {
  const value = error as {status?:number;message?:string;info?:{error?:{code?:string}}}|null;
  if(value?.status === 401 || value?.status === 403) return '登录已失效或无权限，请重新登录工作台后核对。';
  if(value?.status === 404) return '该项目来源或正文快照不可读，请核对来源范围。';
  if([502,503,504].includes(value?.status || 0) || /OFFLINE|UNAVAILABLE|TIMEOUT|离线|超时/.test(`${value?.info?.error?.code || ''} ${value?.message || ''}`)) return bodyStatusLabel('offline');
  return '正文读取未完成；请稍后重试或检查来源与存证。';
}
