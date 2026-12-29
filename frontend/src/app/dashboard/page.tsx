"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { AppShell } from "@/components/AppShell";
import { RiskBadge, StatusBadge } from "@/components/StatusBadge";
import { KpiRow, KpiSkeleton, ListSkeleton, Notice, SectionTitle } from "@/components/ui";
import { ApiError, apiFetch } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { plural, timeLeft } from "@/lib/format";
import { useMasterLists } from "@/lib/masterLists";
import {
  OfficerDashboardSummary,
  ProactiveRecommendation,
  SLAOverviewResponse,
  StaffComplaintListItem,
} from "@/lib/types";

export default function OfficerDashboardPage() {
  const { session, logout, eventSeq } = useAuth();
  const [summary, setSummary] = useState<OfficerDashboardSummary | null>(null);
  const [slaOverview, setSlaOverview] = useState<SLAOverviewResponse | null>(null);
  const [queue, setQueue] = useState<StaffComplaintListItem[]>([]);
  const [recs, setRecs] = useState<ProactiveRecommendation[]>([]);
  const { categoryName, departmentName } = useMasterLists();
  const [error, setError] = useState<string | null>(null);
  const [analyticsNote, setAnalyticsNote] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const loadData = useCallback(async () => {
    if (!session?.accessToken) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const opts = { token: session.accessToken, onUnauthorized: logout, signal: controller.signal };

    const [sumRes, queueRes, slaRes, recRes] = await Promise.allSettled([
      apiFetch<OfficerDashboardSummary>("/staff/dashboard/summary", opts).then((res) => {
        if (!controller.signal.aborted) {
          setSummary(res);
          setError(null);
        }
        return res;
      }),
      apiFetch<{ items: StaffComplaintListItem[] }>("/staff/complaints?limit=50", opts).then(
        (res) => {
          if (!controller.signal.aborted) {
            setQueue(res.items);
          }
          return res;
        },
      ),
      apiFetch<SLAOverviewResponse>("/analytics/sla", opts).then((res) => {
        if (!controller.signal.aborted) {
          setSlaOverview(res);
          setAnalyticsNote(null);
        }
        return res;
      }),
      apiFetch<{ items: ProactiveRecommendation[] }>(
        "/recommendations?status=pending_review&limit=6",
        opts,
      ).then((res) => {
        if (!controller.signal.aborted) {
          setRecs(res.items);
        }
        return res;
      }),
    ]);

    if (controller.signal.aborted) return;
    const coreFailed = sumRes.status === "rejected" && queueRes.status === "rejected";
    if (coreFailed) {
      const reason = sumRes.reason;
      if (!(reason instanceof DOMException && reason.name === "AbortError")) {
        setError(
          reason instanceof ApiError
            ? reason.message
            : "We could not load the overview. Please try again.",
        );
      }
      return;
    }
    if (slaRes.status === "rejected" && !(slaRes.reason instanceof DOMException && slaRes.reason.name === "AbortError")) {
      setAnalyticsNote("SLA risk ranking is temporarily delayed; showing active complaints by recency.");
    } else if (recRes.status === "rejected" && !(recRes.reason instanceof DOMException && recRes.reason.name === "AbortError")) {
      setAnalyticsNote("Proactive recommendations panel failed to refresh.");
    } else {
      setError(null);
    }
  }, [session?.accessToken, logout]);

  useEffect(() => {
    void loadData();
    return () => {
      abortRef.current?.abort();
    };
  }, [loadData, eventSeq]);

  const complaints = new Map(queue.map((item) => [item.complaint_id, item]));
  const actFirstSla = [...(slaOverview?.items ?? [])]
    .sort(
      (a, b) =>
        Number(b.is_already_overdue) - Number(a.is_already_overdue) ||
        a.hours_remaining - b.hours_remaining,
    )
    .slice(0, 8);
  const fallbackActFirst = queue
    .filter((item) => item.status !== "resolved" && item.status !== "closed")
    .slice(0, 8);
  const toReview = summary?.awaiting_human_review ?? 0;
  const risks = Object.entries(slaOverview?.risk_distribution ?? {});
  const riskMax = Math.max(1, ...risks.map(([, count]) => count));

  return (
    <AppShell
      allowedRoles={["officer", "supervisor", "admin"]}
      title={
        !summary
          ? "Overview"
          : toReview > 0
            ? `${plural(toReview, "complaint needs", "complaints need")} a person to decide`
            : "No complaint is waiting for a decision"
      }
      subtitle={
        summary &&
        `${plural(summary.open_complaints, "complaint")} open, ${summary.resolved_complaints} finished.`
      }
      action={
        toReview > 0 ? (
          <Link href="/dashboard/complaints?review=1" className="btn btn-primary">
            Review {toReview === 1 ? "it" : `these ${toReview}`}
          </Link>
        ) : undefined
      }
    >
      {error && (
        <Notice tone="error" onRetry={() => void loadData()}>
          {error}
        </Notice>
      )}

      {!summary && queue.length === 0 ? (
        !error && (
          <>
            <KpiSkeleton count={5} />
            <ListSkeleton rows={5} label="Loading complaints" />
          </>
        )
      ) : (
        <>
          {analyticsNote && (
            <Notice tone="error" onRetry={() => void loadData()}>
              {analyticsNote}
            </Notice>
          )}
          {summary ? (
            <KpiRow
              label="Key figures"
              items={[
                {
                  label: "Overdue",
                  value: summary.overdue_complaints,
                  note: "Open past the target time",
                  alarm: summary.overdue_complaints > 0,
                  link: { href: "/dashboard/complaints?target=overdue", label: "See overdue" },
                },
                {
                  label: "Due soon",
                  value: slaOverview ? slaOverview.approaching_sla_deadline_count : "…",
                  note: "Less than 24 hours left",
                  link: { href: "#act-first", label: "See the order" },
                },
                {
                  label: "Likely to be late",
                  value: summary.high_risk_complaints,
                  note: "High or critical risk. Experimental estimate",
                  link: { href: "/dashboard/complaints?target=high_risk", label: "See at risk" },
                },
                {
                  label: "Reopened by citizens",
                  value: summary.reopened_complaints,
                  note: "The citizen said it was not fixed",
                  link: { href: "/dashboard/complaints?status=reopened", label: "See reopened" },
                },
                {
                  label: "Active incidents",
                  value: summary.active_incidents,
                  note: "Several complaints about one problem",
                  link: { href: "/dashboard/incidents", label: "See incidents" },
                },
              ]}
            />
          ) : (
            <KpiSkeleton count={5} />
          )}

          <div className="grid gap-x-16 gap-y-12 xl:grid-cols-[minmax(0,2.1fr)_minmax(0,1fr)]">
            <section id="act-first" className="scroll-mt-24">
              <SectionTitle
                action={
                  <Link href="/dashboard/complaints" className="text-link py-1 font-medium">
                    See all complaints
                  </Link>
                }
              >
                Act on these first
              </SectionTitle>
              {actFirstSla.length === 0 && fallbackActFirst.length === 0 ? (
                <p className="mt-4 text-[17px] text-iron">
                  No open complaints. New ones appear here as they arrive.
                </p>
              ) : actFirstSla.length > 0 ? (
                <ul className="mt-3 divide-y divide-brand-100">
                  {actFirstSla.map((item) => {
                    const row = complaints.get(item.complaint_id);
                    return (
                      <li
                        key={item.complaint_id}
                        className="grid gap-x-8 gap-y-1.5 py-5 md:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)_minmax(0,0.9fr)]"
                      >
                        <div>
                          <Link
                            href={`/dashboard/complaints/${item.complaint_id}`}
                            className="text-[18px] leading-6 font-semibold underline-offset-4 hover:underline"
                          >
                            {categoryName(item.category_code, row?.category_label)}
                          </Link>
                          <p className="mt-0.5 text-[16px] text-iron">
                            {row?.location && `${row.location}, `}
                            <span className="tabular-nums">{item.complaint_id}</span>
                          </p>
                        </div>
                        <div className="text-[16px]">
                          <StatusBadge value={item.status} />
                          <p className="mt-0.5 text-iron">
                            {departmentName(row?.assigned_department_code) ?? "No department yet"}
                          </p>
                        </div>
                        <div className="text-[16px]">
                          <p
                            className={`font-semibold tabular-nums ${item.is_already_overdue ? "text-danger" : ""}`}
                          >
                            {timeLeft(item.hours_remaining)}
                          </p>
                          <p className="mt-0.5 text-iron">
                            Late risk: <RiskBadge value={item.prediction.risk_level} />
                          </p>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <ul className="mt-3 divide-y divide-brand-100">
                  {fallbackActFirst.map((row) => (
                    <li
                      key={row.complaint_id}
                      className="grid gap-x-8 gap-y-1.5 py-5 md:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)_minmax(0,0.9fr)]"
                    >
                      <div>
                        <Link
                          href={`/dashboard/complaints/${row.complaint_id}`}
                          className="text-[18px] leading-6 font-semibold underline-offset-4 hover:underline"
                        >
                          {categoryName(row.category_code, row.category_label)}
                        </Link>
                        <p className="mt-0.5 text-[16px] text-iron">
                          {row.location && `${row.location}, `}
                          <span className="tabular-nums">{row.complaint_id}</span>
                        </p>
                      </div>
                      <div className="text-[16px]">
                        <StatusBadge value={row.status} />
                        <p className="mt-0.5 text-iron">
                          {departmentName(row.assigned_department_code) ?? "No department yet"}
                        </p>
                      </div>
                      <div className="text-[16px]">
                        <p className="text-iron">
                          Late risk: <RiskBadge value={row.sla_risk_level ?? "unknown"} />
                        </p>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <div className="space-y-12">
              <section>
                <SectionTitle>Risk of being late</SectionTitle>
                <p className="mt-1.5 text-[16px] leading-6 text-iron">
                  Open complaints by estimated risk. Learned from synthetic past cases, so use it as
                  a hint only.
                </p>
                <dl className="mt-5 space-y-3 text-[16px]">
                  {risks.map(([band, count]) => (
                    <div key={band} className="grid grid-cols-[132px_minmax(0,1fr)] items-center gap-4">
                      <dt>
                        <RiskBadge value={band} />
                      </dt>
                      <dd className="flex items-center gap-3 font-semibold tabular-nums">
                        <span
                          aria-hidden
                          className="h-5 rounded-r-[4px] bg-brand"
                          style={{ width: `${(count / riskMax) * 80}%` }}
                        />
                        {count}
                      </dd>
                    </div>
                  ))}
                </dl>
              </section>

              <section>
                <SectionTitle>Suggestions to review</SectionTitle>
                {recs.length === 0 ? (
                  <p className="mt-3 text-[17px] leading-7 text-iron">
                    No suggestions waiting. The system adds one when it sees a likely delay or a
                    repeat problem.
                  </p>
                ) : (
                  <ul className="mt-2 divide-y divide-brand-100">
                    {recs.map((rec) => (
                      <li key={rec.recommendation_id} className="py-4 text-[16px] leading-6">
                        <p className="text-[17px] font-semibold">{rec.title}</p>
                        <p className="mt-1 text-iron">{rec.reason}</p>
                        {rec.complaint_id && (
                          <Link
                            href={`/dashboard/complaints/${rec.complaint_id}`}
                            className="text-link mt-1 inline-block py-1 font-medium"
                          >
                            Open {rec.complaint_id}
                          </Link>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            </div>
          </div>
        </>
      )}
    </AppShell>
  );
}
