import type { MigrationIsolation } from '../api/types';

export const MIGRATION_READ_ONLY_MESSAGE = '迁移历史任务只读：原状态与回执已保留，可查看和下载产物。请新建任务继续工作。';

export function isMigrationReadOnly(task?: { migration_isolation?: MigrationIsolation } | null): boolean {
  return task?.migration_isolation?.read_only === true;
}
