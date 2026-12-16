export type FirstCommentResultLike = {
  status: string;
  failureKind?: string;
  failureStage?: string;
  userMessage?: string;
  recommendedAction?: string;
  error?: string;
  scriptMessage?: string;
  stdout?: string;
  lastStep?: string;
  steps?: string[];
  workUrl?: string;
};

export type FirstCommentFailurePresentation = {
  statusLabel: string;
  message: string;
  primaryAction: 'retry' | 'verify';
  primaryLabel: string;
  canVerifyReadback: boolean;
  showWorkUrlFallback: boolean;
};

function hasReachedType(input: FirstCommentResultLike): boolean {
  const steps = input.steps ?? [];
  return (
    steps.includes('TYPE') ||
    input.lastStep === 'TYPE' ||
    input.lastStep === 'READBACK' ||
    input.lastStep === 'VERIFY'
  );
}

function isLegacyLookupFailure(input: FirstCommentResultLike): boolean {
  const diagnostic = `${input.error ?? ''} ${input.scriptMessage ?? ''} ${input.stdout ?? ''} ${input.lastStep ?? ''}`;
  return /NO_TITLE_MATCH|bv_not_found|作品列表|未匹配到.*作品|work[_ ]?(?:url|id).*not[_ ]?found|BV_FETCH|SEARCH/i.test(
    diagnostic,
  );
}

export function getFirstCommentFailurePresentation(
  input: FirstCommentResultLike,
): FirstCommentFailurePresentation {
  const reachedType = hasReachedType(input);
  const lookupFailed =
    input.failureKind === 'work_lookup_failed' ||
    input.failureStage === 'locate_work' ||
    isLegacyLookupFailure(input);
  const readbackUnverified =
    input.failureKind === 'readback_unverified' ||
    input.failureStage === 'readback' ||
    input.recommendedAction === 'verify_readback';
  const fillFailed = input.failureKind === 'comment_fill_failed' || input.failureStage === 'fill';
  const canVerifyReadback = reachedType && (readbackUnverified || Boolean(input.workUrl));

  let message = input.userMessage?.trim() ?? '';
  if (!message && lookupFailed) {
    message = /NO_TITLE_MATCH|bv_not_found/i.test(input.error ?? '')
      ? '未匹配到已发布作品'
      : '未能自动定位已发布作品';
  } else if (!message && readbackUnverified) {
    message = '首评可能已经写入，但尚未取得一致回读';
  } else if (!message && fillFailed) {
    message = '未能把首评写入评论框';
  } else if (!message) {
    message = '自动执行未完成，请查看技术详情';
  }

  if (input.recommendedAction === 'verify_readback' && canVerifyReadback) {
    return {
      statusLabel: '回读待确认',
      message,
      primaryAction: 'verify',
      primaryLabel: '验证填写结果',
      canVerifyReadback,
      showWorkUrlFallback: false,
    };
  }

  return {
    statusLabel: lookupFailed
      ? '定位作品失败'
      : readbackUnverified
        ? '回读待确认'
        : fillFailed
          ? '写入失败'
          : '执行未完成',
    message,
    primaryAction: 'retry',
    primaryLabel: lookupFailed ? '重新识别作品' : fillFailed ? '重新填写' : '重新执行',
    canVerifyReadback,
    showWorkUrlFallback: lookupFailed && !input.workUrl,
  };
}

export function splitFirstCommentCards<T extends { status: string }>(cards: T[]): {
  activeCards: T[];
  skippedCards: T[];
} {
  const skippedCards = cards.filter(
    (card) => card.status === 'skipped' || card.status === 'skipped_by_user',
  );
  const activeCards = cards.filter(
    (card) => card.status !== 'skipped' && card.status !== 'skipped_by_user',
  );
  return { activeCards, skippedCards };
}

export function formatFirstCommentSummary(cards: Array<{ status: string }>): string {
  const { activeCards, skippedCards } = splitFirstCommentCards(cards);
  const filledCount = activeCards.filter((card) => card.status === 'filled').length;
  const pendingCount = activeCards.length - filledCount;
  const activeSummary = `目标${activeCards.length}个平台：${filledCount}个已填入，${pendingCount}个待处理`;
  return skippedCards.length > 0
    ? `${activeSummary}；另有${skippedCards.length}个平台按规则跳过`
    : activeSummary;
}

function asObject(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function collectPlatformStatuses(
  source: unknown,
  statuses: Map<string, string>,
): void {
  const receipt = asObject(source);
  const results = asObject(receipt?.platform_results);
  if (!results) return;
  for (const [code, rawResult] of Object.entries(results)) {
    const result = asObject(rawResult);
    if (typeof result?.status === 'string') statuses.set(code, result.status);
  }
}

export function countPendingFirstCommentPlatforms(
  artifacts: Array<{ artifact_type?: string; content?: unknown }>,
  toolOperations: unknown[],
): number {
  const statuses = new Map<string, string>();
  // 旧工具回执只作为最低优先级兼容源。正式 TaskView 已仅下发安全摘要，
  // 因此不能再依赖 operation.receipt 才能得出首评业务状态。
  for (const rawOperation of toolOperations) {
    const operation = asObject(rawOperation);
    if (operation?.stage_id === 'first_comment_fill') {
      collectPlatformStatuses(operation.receipt, statuses);
    }
  }
  for (const artifact of artifacts) {
    if (artifact.artifact_type === 'first_comment_receipt') {
      collectPlatformStatuses(artifact.content, statuses);
    }
  }
  // 失败或部分完成时，执行器会把每个平台的最新状态持久化回当前首评包；
  // 它是恢复链上的当前真相，必须覆盖旧成功回执与旧工具操作。
  for (const artifact of artifacts) {
    if (artifact.artifact_type !== 'first_comment_package') continue;
    const content = asObject(artifact.content);
    const comments = asObject(content?.comments);
    if (comments) {
      for (const [code, rawComment] of Object.entries(comments)) {
        const comment = asObject(rawComment);
        if (typeof comment?.status === 'string') statuses.set(code, comment.status);
      }
    }
    const skipped = asObject(content?.skipped_platforms);
    if (skipped) {
      for (const [code, decision] of Object.entries(skipped)) {
        if (asObject(decision)) statuses.set(code, 'skipped_by_user');
      }
    }
  }
  return [...statuses.values()].filter(
    (status) => status !== 'filled' && status !== 'skipped' && status !== 'skipped_by_user',
  ).length;
}
