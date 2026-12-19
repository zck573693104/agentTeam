/** 控制台 API client(v2 内核;类型与后端 agentteam/v2 响应对齐)。 */

import { api } from "./client";

// ---- 类型 ----
export interface V2Worker {
  name: string;
  system_prompt: string;
  /** dsh 模型路由:{ provider, model, reasoning_effort?, max_tokens? };null = 部署默认 */
  model: Record<string, any> | null;
  /** 遗留字段:自维护执行层的工具白名单,现已不生效 */
  tools: string[];
  skills: string[];
  /** 人工审批开关:空 = 越出工作区的操作自动拒绝;非空 = 越界转人工 */
  approval_targets: string[];
  /** 步数上限(一个模型步 = 一步);0 = 不限 */
  max_iterations: number;
  enabled: boolean;
  org_node_id?: string | null;
}

export interface V2OrgNode {
  id: string;
  parent_id: string | null;
  name: string;
  kind: string;
  position: number;
  children: V2OrgNode[];
}

export interface V2Mandate {
  basis: "explicit" | "inferred";
  submitted_by: string;
  policy_version: string;
  scope: string | null;
}

export interface V2Ticket {
  id: string;
  title: string;
  task: string;
  status: "pending" | "running" | "waiting_human" | "done" | "failed" | "cancelled";
  worker_name: string | null;
  thread_id: string | null;
  repo_path: string | null;      // A2: 关联 git 仓库(工作区为 worktree)
  budget_tokens: number;         // A1: token 预算(0 = 不限额)
  mandate: V2Mandate | null;
  result: string | null;
  created_at: string;
  updated_at: string;
  ended_at: string | null;
  sessions?: V2Session[];
}

export interface V2Session {
  id: string;
  ticket_id: string;
  worker_name: string;
  workspace_dir: string;
  status: string;
  iterations: number;
  max_iterations: number;
  tokens_in: number;
  tokens_out: number;
  created_at: string;
  updated_at: string;
}

export interface V2Message {
  id: number;
  session_id: string;
  role: "system" | "user" | "assistant" | "tool";
  content: string;
  tool_calls: { name: string; args: Record<string, any>; id: string }[] | null;
  tool_call_id: string | null;
  created_at: string;
}

export interface V2Event {
  id: number;
  ticket_id: string;
  session_id: string | null;
  type: string;
  actor: string;
  payload: Record<string, any>;
  created_at: string;
}

export interface V2Attention {
  id: string;
  ticket_id: string;
  session_id: string;
  type: "approval" | "question" | "budget" | "proposal";
  payload: {
    tool?: string;
    args?: Record<string, any>;
    worker?: string;
    question?: string;
    draft_reply?: string;
    decision_effect?: string;
    diff?: string;
    used?: number;
    limit?: number;
    skill_name?: string;
    content?: string;
    summary?: string;
    /** 审批:dsh 沙箱给出的越界原因 */
    reason?: string | null;
    /** 提问:工人经 ask_user_question 给出的结构化问题(含选项) */
    questions?: { id: string; question: string; header?: string; options?: string[] }[];
  };
  status: "pending" | "decided";
  decision: string | null;
  decided_by: string | null;
  reason: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface V2Thread {
  id: string;
  source: string;
  thread_key: string;
  title: string | null;
  created_at: string;
  triggers?: V2Trigger[];
  tickets?: V2Ticket[];
}

export interface V2Trigger {
  id: string;
  thread_id: string;
  actor: string;
  text: string;
  at: string;
  raw?: Record<string, any>;
}

export interface V2Source {
  name: string;
  kind: "webhook" | "github" | "feishu";
  config: Record<string, any>;
  enabled: boolean;
  created_at: string;
}

export interface V2Evaluation {
  id: string;
  trigger_id: string;
  gate: Record<string, any>;
  decision: "accepted" | "rejected" | "would_accept";
  reason: string | null;
  ticket_id: string | null;
  created_at: string;
}

// ---- 通用 ----
const BASE = "/api";
export const v2Get = <T>(path: string) => api<T>(BASE + path);
export const v2Post = <T>(path: string, body: unknown) =>
  api<T>(BASE + path, { method: "POST", body: JSON.stringify(body) });
export const v2Put = <T>(path: string, body: unknown) =>
  api<T>(BASE + path, { method: "PUT", body: JSON.stringify(body) });
export const v2Delete = <T>(path: string) => api<T>(BASE + path, { method: "DELETE" });

// ---- B8 Dashboard / B7 diff ----
export interface V2Dashboard {
  tickets: { by_status: Record<string, number>; total: number };
  tokens_total: number;
  workers: { total: number; enabled: number };
  attentions_pending: number;
  outbox: Record<string, number>;
  sources: { total: number; enabled: number };
  threads: number;
  events_recent_1h: number;
}

export interface V2ChangeSet {
  is_git: boolean;
  base: string | null;
  stat: string;
  patch: string;
  note?: string;
}

export const getDashboard = () => v2Get<V2Dashboard>("/dashboard");
export const getTicketDiff = (ticketId: string) =>
  v2Get<V2ChangeSet>(`/tickets/${ticketId}/diff`);
