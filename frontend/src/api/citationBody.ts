import { fetcher } from './fetcher';
import { citationBodyPath, type CitationBodyTarget, type BodyPage } from '../utils/citationBody';
export function readCitationBody(target:CitationBodyTarget,snapshot?:number,offset=0):Promise<BodyPage> {
  return fetcher(citationBodyPath(target,snapshot,offset)) as Promise<BodyPage>;
}
