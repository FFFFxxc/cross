"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { api } from "@/lib/client-api";
import { activityLabel, activityStatus } from "./activity-list";
import { AppShell } from "./app-shell";
import { StatusCards } from "./status-cards";

type Overview = Parameters<typeof StatusCards>[0]["overview"] & {
  latestActivity: { kind: string; status: string; createdAt: string; error: string | null } | null;
};

export function OverviewClient() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    let timer: number;
    async function load() {
      try {
        const data = await api<Overview>("/api/overview");
        if (active) { setOverview(data); setError(""); }
      } catch {
        if (active) setError("Нет связи с панелью. Проверьте подключение.");
      }
      if (active) timer = window.setTimeout(load, 30000);
    }
    void load();
    return () => { active = false; window.clearTimeout(timer); };
  }, [refresh]);
  return (
    <AppShell>
      <div className="hero">
        <div><h1>Публикации</h1><p>Telegram и MAX · обновление каждые 30 секунд</p></div>
        <Link href="/queue" className="button primary">Открыть очередь</Link>
      </div>
      {error ? <div role="alert" className="notice error">{error} <button type="button" onClick={() => { setOverview(null); setError(""); setRefresh(v => v + 1); }}>Повторить</button></div> :
        overview ? <StatusCards overview={overview} /> : <p className="notice">Проверяю состояние…</p>}
      {!error && overview?.latestActivity ? (
        <section className="panel"><h2>Последнее действие</h2><p>{activityLabel(overview.latestActivity.kind)} · {activityStatus(overview.latestActivity.status)}</p>{overview.latestActivity.error ? <p className="error">{overview.latestActivity.error}</p> : null}</section>
      ) : null}
    </AppShell>
  );
}
