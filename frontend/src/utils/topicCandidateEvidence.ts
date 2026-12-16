export type TopicCandidateEvidenceMatch = {
  recordId: string;
  title: string;
  platform: string;
};

export type TopicCandidateEvidenceView = {
  candidateId: string;
  title: string | null;
  historyReference: {
    status: string;
    sampleCount: number | null;
    meanReads: number | null;
    confidence: string | null;
    sourceKind: string | null;
  };
  publicationHistoryCheck: {
    status: string;
    message: string | null;
    matchCount: number | null;
    matchesTruncated: boolean;
    matches: TopicCandidateEvidenceMatch[];
  };
  sourceContext: {
    status: string;
    reasonCode: string | null;
    message: string | null;
  };
};

export type TopicCandidateEvidenceSelection =
  | { status: 'ready'; evidence: TopicCandidateEvidenceView }
  | {
      status:
        | 'loading'
        | 'transport_error'
        | 'not_ready'
        | 'contract_mismatch'
        | 'identity_mismatch'
        | 'not_found';
      evidence: null;
    };

type CandidateEvidenceIdentity = {
  taskId: string;
  artifactId: string;
  contentHash: string;
  candidateGroup: string;
  candidateId: string;
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asText(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function asNonNegativeNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? value
    : null;
}

function asNonNegativeInteger(value: unknown): number | null {
  const number = asNonNegativeNumber(value);
  return number === null ? null : Math.trunc(number);
}

function safeMatches(value: unknown): TopicCandidateEvidenceMatch[] {
  if (!Array.isArray(value)) return [];
  const matches: TopicCandidateEvidenceMatch[] = [];
  for (const rawMatch of value.slice(0, 20)) {
    const match = asRecord(rawMatch);
    const recordId = asText(match?.record_id);
    const title = asText(match?.title);
    const platform = asText(match?.platform);
    if (!recordId || !title || !platform) continue;
    matches.push({ recordId, title, platform });
  }
  return matches;
}

export function selectTopicCandidateEvidence(
  payload: unknown,
  identity: CandidateEvidenceIdentity,
  requestState: { isLoading?: boolean; error?: unknown } = {},
): TopicCandidateEvidenceSelection {
  if (requestState.isLoading) {
    return { status: 'loading', evidence: null };
  }
  if (requestState.error) {
    return { status: 'transport_error', evidence: null };
  }
  const root = asRecord(payload);
  if (
    root?.schema_version !== 'topic-candidate-evidence.v1'
    || root.projection_origin !== 'persisted_topic_brief'
  ) {
    return { status: 'contract_mismatch', evidence: null };
  }
  if (root.status !== 'ready') {
    return { status: 'not_ready', evidence: null };
  }

  const artifact = asRecord(root.artifact);
  if (
    root.task_id !== identity.taskId
    || artifact?.artifact_id !== identity.artifactId
    || artifact?.content_hash !== identity.contentHash
  ) {
    return { status: 'identity_mismatch', evidence: null };
  }

  const groups = Array.isArray(root.groups) ? root.groups : [];
  const group = groups
    .map(asRecord)
    .find((item) => item?.candidate_group === identity.candidateGroup);
  const items = Array.isArray(group?.items) ? group.items : [];
  const candidate = items
    .map(asRecord)
    .find((item) => item?.candidate_id === identity.candidateId);
  if (!candidate) {
    return { status: 'not_found', evidence: null };
  }

  const history = asRecord(candidate.history_reference);
  const historyStatus = asText(history?.status) || 'unavailable';
  const sampleCount = asNonNegativeInteger(history?.sample_count);
  const meanReads = historyStatus === 'ok' && sampleCount !== null && sampleCount > 0
    ? asNonNegativeNumber(history?.mean_reads)
    : null;
  const confidence = asText(history?.confidence);

  const publication = asRecord(candidate.publication_history_check);
  const sourceContext = asRecord(candidate.source_context);

  return {
    status: 'ready',
    evidence: {
      candidateId: identity.candidateId,
      title: asText(candidate.title),
      historyReference: {
        status: historyStatus,
        sampleCount,
        meanReads,
        confidence: confidence && ['high', 'medium', 'low'].includes(confidence)
          ? confidence
          : null,
        sourceKind: asText(history?.source_kind),
      },
      publicationHistoryCheck: {
        status: asText(publication?.status) || 'unavailable',
        message: asText(publication?.message),
        matchCount: asNonNegativeInteger(publication?.match_count),
        matchesTruncated: publication?.matches_truncated === true,
        matches: safeMatches(publication?.matches),
      },
      sourceContext: {
        status: asText(sourceContext?.status) || 'unavailable',
        reasonCode: asText(sourceContext?.reason_code),
        message: asText(sourceContext?.message),
      },
    },
  };
}
