import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiFetch } from './client';
import { FALLBACK_REFRESH_MS } from './refreshRules';
import type { APIListResponse, APIResponse } from '@/types';

// ─────────────────────────────────────────────────────────────────────────────
// 类型：对齐 docs/workflow-observability-design.md §2.1 / §2.2 的表结构。
// 观测层新表 workflow_runs / workflow_agents 是「不可变文件的可重建缓存」，
// 前端只读展示，不做任何写投影。
// ─────────────────────────────────────────────────────────────────────────────

// killed/failed 是真实存在的终态（本机实测约 10% 的 run 以此收尾），
// 后端 status 为自由字符串——保留 (string & {}) 兜底未知新状态不炸类型。
export type WorkflowStatus =
  | 'planned'
  | 'running'
  | 'completed'
  | 'interrupted'
  | 'killed'
  | 'failed'
  | (string & {});
// Stored verbatim from the Workflow JSON; a failed agent is "error" (see AgentStateBadge).
export type WorkflowAgentState = 'queued' | 'start' | 'running' | 'progress' | 'done' | 'error' | 'failed' | (string & {});

export interface WorkflowPhase {
  index: number;
  title: string;
}

export interface WorkflowRun {
  /** The node whose session ran it (multi-host sync); empty: not recorded. */
  origin_node?: string;
  id: string;
  wf_id: string;
  project_id?: string | null;
  team_id?: string | null;
  session_id?: string | null;
  cc_task_id?: string | null;
  name: string;
  status: WorkflowStatus;
  /** 数据面溯源：hook（仅骨架）/ file（文件对账）/ hook+file */
  source: string;
  phases: WorkflowPhase[];
  /**
   * 静态下限：启动脚本里字面 agent() 调用数（hook 解析）。**不是目标数**，
   * 也不随实际抬高。0 = 没有静态解析结果（多为文件对账补录）→ 计划未知，非零计划。
   */
  planned_agent_count: number;
  /** 动态扇出节点数（pipeline / .map / while）；>0 时实际大于计划属正常 */
  dynamic_nodes?: number;
  /** 实际注册的 agent 数——终态以它为权威 */
  agent_count: number;
  total_tokens: number;
  total_tool_calls: number;
  duration_ms?: number | null;
  summary?: string | null;
  result?: unknown;
  script_path?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  created_at: string;
  updated_at: string;
  // ── Phase 2 live 观测列（运行期近似值，终态由 wf_<id>.json 文件值覆盖，design §10.1）──
  /** 运行期 token 估值 = Σ agent lastCtx（cached agent 记 0）；终态 UI 切回 total_tokens */
  live_tokens?: number | null;
  /** max(journal 与全部 agent-*.jsonl 的 mtime)；interrupted 判定依据 + UI「最后活动」 */
  last_activity_at?: string | null;
  /** journal.jsonl 已消费字节水位（服务端 tail 用，UI 仅透传不展示） */
  journal_offset?: number | null;
  /** wf_<id>.json 的 mtime_ns:size 指纹（reconcile 廉价跳过，UI 仅透传不展示） */
  source_fingerprint?: string | null;
}

export interface WorkflowAgent {
  /** The node whose session ran it (multi-host sync); empty: not recorded. */
  origin_node?: string;
  id: string;
  run_id: string;
  wf_id: string;
  project_id?: string | null;
  cc_agent_id: string;
  os_agent_id?: string | null;
  label: string;
  phase_index?: number | null;
  phase_title?: string | null;
  model?: string | null;
  state: WorkflowAgentState;
  tokens: number;
  tool_calls: number;
  duration_ms?: number | null;
  last_tool_name?: string | null;
  last_tool_summary?: string | null;
  prompt_preview?: string | null;
  result_preview?: string | null;
  started_at?: string | null;
  queued_at?: string | null;
  created_at: string;
  updated_at: string;
  /** Phase 2：该 agent jsonl 的 mtime；泳道 running bar 右端锚点 */
  last_activity_at?: string | null;
}

export interface WorkflowFilters {
  status?: string;
  project_id?: string;
  limit?: number;
  /** Only runs of this node (multi-host sync); '' for those from before the cut-over. */
  origin?: string;
}

/** POST /api/workflows/reconcile (WorkflowReconcileResult): `errors` counts the files it could not read. */
export interface ReconcileResult {
  success: boolean;
  ingested: number;
  updated: number;
  errors: number;
  /** Every run file looked at, unchanged ones included. */
  scanned: number;
}

// 兼容两种端点契约：APIListResponse<T>（{data,total,message}，对齐 events/teams）
// 或裸数组 T[]（frontendPlan 里的 apiFetch<WorkflowRun[]> 简写）。API 尚在并行开发，
// 两种形态都归一为数组，保证真实调用路径落地即可用。
function toList<T>(res: APIListResponse<T> | T[] | null | undefined): T[] {
  if (Array.isArray(res)) return res;
  if (res && Array.isArray(res.data) && (!('success' in res) || res.success !== false)) return res.data;
  throw new Error('Invalid workflow list response');
}

// 详情端点契约为裸 WorkflowRun（design §4），但也兼容被 APIResponse 包裹的情况。
function unwrapRun(res: APIResponse<WorkflowRun> | WorkflowRun): WorkflowRun {
  if (res && typeof res === 'object' && 'data' in res && !('wf_id' in res)) {
    return (res as APIResponse<WorkflowRun>).data;
  }
  return res as WorkflowRun;
}

/**
 * 运行列表。含 running 的列表每 15 秒轮询一次：某次 completed 事件丢失时，靠它触发文件对账补齐；
 * 全部结束后退回兜底周期。
 */
export function useWorkflows(filters?: WorkflowFilters) {
  // A run's result and whole summary are most of its row; its own page reads them.
  const params = new URLSearchParams({ fields: 'card' });
  if (filters?.status) params.set('status', filters.status);
  if (filters?.project_id) params.set('project_id', filters.project_id);
  if (filters?.limit) params.set('limit', String(filters.limit));
  if (filters?.origin !== undefined) params.set('origin', filters.origin);
  const url = `/api/workflows?${params}`;

  return useQuery({
    queryKey: ['workflows', filters ?? {}],
    queryFn: async (): Promise<WorkflowRun[]> => {
      const res = await apiFetch<APIListResponse<WorkflowRun> | WorkflowRun[]>(url);
      return toList(res);
    },
    refetchInterval: (query) =>
      (query.state.data ?? []).some((r) => r.status === 'running') ? 15000 : FALLBACK_REFRESH_MS,
  });
}

/** 运行详情。running 态挂轮询兜底完成检测（文件对账在服务端）。 */
export function useWorkflow(wfId: string) {
  return useQuery({
    queryKey: ['workflows', wfId],
    enabled: !!wfId,
    queryFn: async (): Promise<WorkflowRun> => {
      const res = await apiFetch<APIResponse<WorkflowRun> | WorkflowRun>(
        `/api/workflows/${encodeURIComponent(wfId)}`,
      );
      return unwrapRun(res);
    },
    refetchInterval: (query) => (query.state.data?.status === 'running' ? 15000 : FALLBACK_REFRESH_MS),
  });
}

/**
 * 逐-agent 遥测（供详情表格 / 相位泳道）。
 * live=true（run 处于 running/interrupted）时每 15 秒轮询一次，与 useWorkflows/useWorkflow 相同；
 * 终态退回兜底周期。不做本地秒级 ticker（design §10.8）。
 */
export function useWorkflowAgents(wfId: string, live = false) {
  return useQuery({
    queryKey: ['workflows', wfId, 'agents'],
    enabled: !!wfId,
    queryFn: async (): Promise<WorkflowAgent[]> => {
      const res = await apiFetch<APIListResponse<WorkflowAgent> | WorkflowAgent[]>(
        `/api/workflows/${encodeURIComponent(wfId)}/agents`,
      );
      return toList(res);
    },
    refetchInterval: live ? 15000 : FALLBACK_REFRESH_MS,
  });
}

/** 手动对账：把 OS 曾离线期间完成的运行的富数据拉进来（POST /reconcile）。 */
export function useReconcileWorkflows() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body?: { session_id?: string; project_dir?: string }) =>
      apiFetch<ReconcileResult>('/api/workflows/reconcile', {
        method: 'POST',
        body: JSON.stringify(body ?? {}),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['workflows'] });
    },
  });
}
