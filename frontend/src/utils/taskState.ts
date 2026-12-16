import type { Artifact, TaskView } from '../api/types';
import { ALL_CANDIDATE_KEYS, extractCandidateId } from './topicCandidateGroups';

function topicBrief(taskView: TaskView): Record<string, unknown> | null {
  const artifact = (taskView.active_artifacts || []).find(
    (item: Artifact) => item.artifact_type === 'topic_brief',
  );
  return artifact?.content && typeof artifact.content === 'object'
    ? (artifact.content as Record<string, unknown>)
    : null;
}

export function hasTopicCandidates(taskView: TaskView): boolean {
  const content = topicBrief(taskView);
  return Boolean(
    content &&
      ALL_CANDIDATE_KEYS.some((key) => {
        const candidates = content[key];
        return (
          Array.isArray(candidates) &&
          candidates.some((candidate) => extractCandidateId(candidate) !== null)
        );
      }),
  );
}

/**
 * 只有父任务状态允许创建子任务、存在候选且尚未创建子任务时，才等待用户选题。
 */
export function isTopicSelectionPending(taskView: TaskView): boolean {
  const task = taskView.task;
  if (
    !task ||
    task.content_type !== 'topic_analysis' ||
    (task.status !== 'completed' && task.status !== 'waiting_human')
  ) return false;
  const childCreated = (taskView.events || []).some(
    (event) => event.event_type === 'control.topic_child_created',
  );
  return !childCreated && hasTopicCandidates(taskView);
}
