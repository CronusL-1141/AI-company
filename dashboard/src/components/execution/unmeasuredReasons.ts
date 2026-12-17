import type { Translations } from '@/i18n';

const PARSER_REFUSED = 'codex_parser_rejected:';

/** Name and hint of why a dispatch has no measured usage (`usage_unmeasurable`), undefined for an unknown code. */
export function unmeasuredReason(t: Translations, code: string): { name: string; hint: string } | undefined {
  const text = t.execution.unmeasuredReasons;
  if (code.startsWith(PARSER_REFUSED)) {
    return { name: text.parserRejected(code.slice(PARSER_REFUSED.length)), hint: text.parserRejectedHint };
  }
  switch (code) {
    case 'api_error_only':
      return { name: text.apiErrorOnly, hint: text.apiErrorOnlyHint };
    case 'no_usage_lines':
      return { name: text.noUsageLines, hint: text.noUsageLinesHint };
    case 'codex_rollout_not_found':
      return { name: text.rolloutNotFound, hint: text.rolloutNotFoundHint };
  }
}
