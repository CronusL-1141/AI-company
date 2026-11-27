import type { UnattributedCode } from '@/api/usage';
import type { Translations } from '@/i18n';

/** Name and hint of an unattributed reason code (UnattributedReason), undefined for an unknown code.
 *  One table for every surface that says why a dispatch has no measured usage. */
export function unattributedReasonLabel(t: Translations, code: string): { name: string; hint: string } | undefined {
  const refused = 'codex_parser_rejected:';
  if (code.startsWith(refused)) {
    return { name: t.usage.reasonParserRejected(code.slice(refused.length)), hint: t.usage.reasonParserRejectedHint };
  }
  const label: Record<Exclude<UnattributedCode, `codex_parser_rejected:${string}`>, { name: string; hint: string }> = {
    no_transcript_path: { name: t.usage.reasonNoPath, hint: t.usage.reasonNoPathHint },
    transcript_gone: { name: t.usage.reasonGone, hint: t.usage.reasonGoneHint },
    not_yet_measured: { name: t.usage.reasonNotMeasured, hint: t.usage.reasonNotMeasuredHint },
    by_design: { name: t.usage.reasonByDesign, hint: t.usage.reasonByDesignHint },
    self_report_absent: {
      name: t.usage.reasonSelfReportAbsent,
      hint: t.usage.reasonSelfReportAbsentHint,
    },
    multi_task_unsplittable: { name: t.usage.reasonMultiTask, hint: t.usage.reasonMultiTaskHint },
    harness_unsupported: {
      name: t.usage.reasonHarnessUnsupported,
      hint: t.usage.reasonHarnessUnsupportedHint,
    },
    transcript_archived: { name: t.usage.reasonArchived, hint: t.usage.reasonArchivedHint },
    in_flight: { name: t.usage.reasonInFlight, hint: t.usage.reasonInFlightHint },
    api_error_only: { name: t.usage.reasonApiErrorOnly, hint: t.usage.reasonApiErrorOnlyHint },
    no_usage_lines: { name: t.usage.reasonNoUsageLines, hint: t.usage.reasonNoUsageLinesHint },
    codex_rollout_not_found: { name: t.usage.reasonRolloutNotFound, hint: t.usage.reasonRolloutNotFoundHint },
  };
  return Object.hasOwn(label, code) ? label[code as keyof typeof label] : undefined;
}
