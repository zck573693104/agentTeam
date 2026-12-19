/**
 * V2 注意件收件箱(v2 默认落地页)。
 *
 * 一次最多一个 Attention 等待人:
 * approval → dsh 沙箱在问「越出工作区的操作放不放行」:批准(授权延续并执行)/拒绝;
 * question → 工人经 ask_user_question 提的结构化问题:回答后解除阻塞。
 */
import { useState } from "react";
import { Input, Popconfirm, Tabs, message } from "antd";
import { Link } from "react-router-dom";
import { useFetch } from "../../hooks/useFetch";
import { v2Post, type V2Attention } from "../../api/v2";
import { PageHeader } from "../../components/PageHeader";

function fmtTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false });
}

function AttentionCard({
  att,
  onDecided,
}: {
  att: V2Attention;
  onDecided: () => void;
}) {
  const [answer, setAnswer] = useState("");
  const [busy, setBusy] = useState(false);

  const decide = async (decision: string, extra?: Record<string, unknown>) => {
    setBusy(true);
    try {
      await v2Post(`/attentions/${att.id}/decide`, { decision, by: "web", ...extra });
      message.success(`已${decision === "approve" ? "批准" : decision === "reject" ? "拒绝" : "回答"}`);
      onDecided();
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const isApproval = att.type === "approval";
  const isBudget = att.type === "budget";
  const isProposal = att.type === "proposal";
  // 工人经 ask_user_question 给出的可选答案(点一下填进回答框;没有选项就是自由文本)
  const options: string[] = att.payload.questions?.[0]?.options ?? [];
  return (
    <div className="at-panel at-panel-corners" style={{ padding: 16 }}>
      <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 10 }}>
        <span className="at-tag" style={{
          color: isApproval || isBudget ? "var(--at-red)"
            : isProposal ? "var(--at-cyan)" : "var(--at-amber)",
        }}>
          {isApproval ? "审批 APPROVAL" : isBudget ? "预算 BUDGET"
            : isProposal ? "技能提案 PROPOSAL" : "提问 QUESTION"}
        </span>
        <Link to={`/v2/tickets/${att.ticket_id}`} className="at-link" style={{ fontSize: 12 }}>
          工单 {att.ticket_id.slice(0, 8)} ↗
        </Link>
      </div>

      {isProposal ? (
        <>
          <div style={{ fontSize: 14, marginBottom: 6 }}>
            复盘提出新技能{" "}
            <b style={{ fontFamily: "var(--at-font-mono)" }}>{att.payload.skill_name}</b>
            {att.payload.summary && (
              <span style={{ fontSize: 12, color: "var(--at-text-faint)" }}>
                {" — "}{att.payload.summary}
              </span>
            )}
          </div>
          <pre style={{ fontSize: 12, padding: 10, margin: "0 0 10px", background: "var(--at-bg-deep)",
            border: "1px solid var(--at-border)", fontFamily: "var(--at-font-mono)",
            whiteSpace: "pre-wrap", maxHeight: 200, overflow: "auto" }}>
            {att.payload.content}
          </pre>
          <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginBottom: 10 }}>
            {att.payload.decision_effect || "approve = 写入技能库并热加载;reject = 丢弃提案"}
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <button className="at-btn-amber" disabled={busy} onClick={() => decide("approve")}>
              ✓ 批准入库
            </button>
            <Popconfirm title="丢弃该技能提案?" onConfirm={() => decide("reject")}>
              <button className="at-link" style={{ color: "var(--at-red)" }}>✕ 丢弃</button>
            </Popconfirm>
          </div>
        </>
      ) : isBudget ? (
        <>
          <div style={{ fontSize: 14, marginBottom: 6 }}>
            Worker 的 Token 预算已耗尽:
            <span style={{ color: "var(--at-red)" }}>
              {((att.payload.used ?? 0) as number).toLocaleString()}
            </span>
            {" / "}{((att.payload.limit ?? 0) as number).toLocaleString()}
          </div>
          <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginBottom: 10 }}>
            {att.payload.decision_effect || "approve = 预算翻倍继续;reject = 终止工单"}
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <button className="at-btn-amber" disabled={busy} onClick={() => decide("approve")}>
              ✓ 追加预算继续
            </button>
            <Popconfirm title="终止工单?(已产出保留)" onConfirm={() => decide("reject")}>
              <button className="at-link" style={{ color: "var(--at-red)" }}>✕ 终止</button>
            </Popconfirm>
          </div>
        </>
      ) : isApproval ? (
        <>
          <div style={{ fontSize: 14, marginBottom: 6 }}>
            Worker <b style={{ fontFamily: "var(--at-font-mono)" }}>{att.payload.worker}</b>{" "}
            请求执行越出工作区的操作{" "}
            <span className="at-tag" style={{ color: "var(--at-red)" }}>{att.payload.tool}</span>
          </div>
          {att.payload.reason && (
            <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginBottom: 8 }}>
              沙箱说明: {att.payload.reason}
            </div>
          )}
          <pre style={{ fontSize: 13, padding: 10, margin: "0 0 10px", background: "var(--at-bg-deep)",
            border: "1px solid var(--at-border)", whiteSpace: "pre-wrap", maxHeight: 180, overflow: "auto" }}>
            {JSON.stringify(att.payload.args || {}, null, 2)}
          </pre>
          {att.payload.diff && (
            <>
              <div className="at-stat-label" style={{ marginBottom: 4 }}>变更预览 (unified diff)</div>
              <pre style={{ fontSize: 12, padding: 10, margin: "0 0 10px", background: "var(--at-bg-deep)",
                border: "1px solid var(--at-border)", fontFamily: "var(--at-font-mono)",
                maxHeight: 220, overflow: "auto" }}>
                {att.payload.diff.split("\n").map((line: string, i: number) => (
                  <div key={i} style={{
                    color: line.startsWith("+") && !line.startsWith("+++") ? "var(--at-green)"
                      : line.startsWith("-") && !line.startsWith("---") ? "var(--at-red)"
                        : line.startsWith("@@") ? "var(--at-cyan)" : "var(--at-text-dim)",
                    whiteSpace: "pre-wrap", wordBreak: "break-all",
                  }}>{line}</div>
                ))}
              </pre>
            </>
          )}
          <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginBottom: 10 }}>
            {att.payload.decision_effect || "approve = 授权延续并执行;reject = 该操作终止"}
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <button className="at-btn-amber" disabled={busy} onClick={() => decide("approve")}>
              ✓ 批准执行
            </button>
            <Popconfirm title="拒绝该操作?worker 可改道" onConfirm={() => decide("reject")}>
              <button className="at-link" style={{ color: "var(--at-red)" }}>✕ 拒绝</button>
            </Popconfirm>
          </div>
        </>
      ) : (
        <>
          <div style={{ fontSize: 14, marginBottom: 6 }}>
            <span style={{ color: "var(--at-amber)" }}>Q:</span>{" "}
            <b>{att.payload.question}</b>
          </div>
          {att.payload.draft_reply && (
            <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginBottom: 10 }}>
              worker 拟回复: {att.payload.draft_reply}
            </div>
          )}
          {options.length > 0 && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 10 }}>
              {options.map((opt) => {
                const picked = answer.trim() === opt;
                return (
                  <button key={opt} type="button" onClick={() => setAnswer(opt)}
                    style={picked ? {} : {
                      background: "transparent", border: "1px solid var(--at-border)",
                      color: "var(--at-text-dim)", padding: "2px 10px", fontSize: 12, cursor: "pointer",
                    }}
                    className={picked ? "at-btn-amber" : undefined}>
                    {opt}
                  </button>
                );
              })}
            </div>
          )}
          <div style={{ display: "flex", gap: 8 }}>
            <Input
              value={answer}
              onChange={(e) => setAnswer(e.target.value)}
              placeholder={options.length ? "点选项,或输入自己的回答" : "输入回答,解除 worker 阻塞"}
              onPressEnter={() => answer.trim() && decide("answer", { answer })}
            />
            <button className="at-btn-amber" disabled={busy || !answer.trim()}
              onClick={() => decide("answer", { answer })}>
              回答
            </button>
          </div>
        </>
      )}
      <div style={{ fontSize: 12, color: "var(--at-text-faint)", marginTop: 10 }}>
        等待中 · {fmtTime(att.created_at)}
      </div>
    </div>
  );
}

function DecidedList() {
  const { data } = useFetch<V2Attention[]>("/api/attentions?status=decided");
  if (!data?.length) {
    return <div style={{ color: "var(--at-text-faint)", fontSize: 13, padding: 20, textAlign: "center" }}>
      ◌ 暂无已决定记录
    </div>;
  }
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      {data.map((a) => (
        <div key={a.id} className="at-panel" style={{ padding: "10px 14px", display: "flex", gap: 12, alignItems: "center" }}>
          <span className="at-tag" style={{ color: a.decision === "approve" ? "var(--at-green)"
            : a.decision === "reject" || a.decision === "revoked" ? "var(--at-red)" : "var(--at-amber)" }}>
            {a.decision}
          </span>
          <span style={{ fontSize: 13, color: "var(--at-text-dim)" }}>
            {a.type === "approval" ? `审批 ${a.payload.tool}`
              : a.type === "budget" ? "预算追加"
                : a.type === "proposal" ? `技能提案 ${a.payload.skill_name}`
                  : `提问 ${a.payload.question}`}
          </span>
          <Link to={`/v2/tickets/${a.ticket_id}`} className="at-link" style={{ fontSize: 12, marginLeft: "auto" }}>
            ↗
          </Link>
        </div>
      ))}
    </div>
  );
}

export default function V2Attention() {
  const { data, loading, refetch } = useFetch<V2Attention[]>("/api/attentions?status=pending");

  return (
    <div>
      <PageHeader
        index="02 · V2 ATTENTION"
        title="注意件收件箱"
        subtitle="Human Inbox"
        action={
          <button className="at-btn-amber" onClick={refetch}>⟳ 刷新</button>
        }
      />
      {loading && !data && (
        <div style={{ padding: 40, textAlign: "center", color: "var(--at-text-faint)", fontFamily: "var(--at-font-mono)", fontSize: 13 }}>
          <span style={{ color: "var(--at-amber)" }}>●</span> LOADING...
        </div>
      )}
      {data && data.length === 0 && (
        <div className="at-panel at-fade-in" style={{ padding: 56, textAlign: "center", color: "var(--at-text-faint)", fontFamily: "var(--at-font-mono)", fontSize: 13 }}>
          ✓ INBOX CLEAR · 无待处理注意件
        </div>
      )}
      <Tabs
        items={[
          {
            key: "pending",
            label: `待处理 (${data?.length ?? 0})`,
            children: (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(420px, 1fr))", gap: 14 }}>
                {(data || []).map((a) => (
                  <AttentionCard key={a.id} att={a} onDecided={refetch} />
                ))}
              </div>
            ),
          },
          { key: "decided", label: "已决定", children: <DecidedList /> },
        ]}
      />
    </div>
  );
}
