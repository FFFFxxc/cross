type Activity = {
  id: string;
  kind: string;
  status: string;
  queueItemId: string | null;
  result: Record<string, unknown> | null;
  error: string | null;
  createdAt: string;
  completedAt: string | null;
};

export function activityStatus(status: string) {
  const names: Record<string, string> = { pending: "Ожидает", processing: "В работе", completed: "Готово", failed: "Ошибка" };
  return names[status] || status;
}

export function ActivityList({ actions }: { actions: Activity[] }) {
  if (!actions.length) return <p className="notice">Действий пока нет.</p>;
  return (
    <div className="activity-list">
      {actions.map((action) => (
        <article className="panel activity-row" key={action.id}>
          <div><strong>{activityLabel(action.kind)}</strong><p>{action.id}{action.queueItemId ? ` · ${action.queueItemId}` : ""}</p></div>
          <div><span className="badge-text">{activityStatus(action.status)}</span><p>{new Date(action.createdAt).toLocaleString("ru-RU")}</p></div>
          {action.result ? <code>{JSON.stringify(action.result)}</code> : null}
          {action.error ? <p className="error">{action.error}</p> : null}
        </article>
      ))}
    </div>
  );
}

export function activityLabel(kind: string) {
  const labels: Record<string, string> = {
    ai_caption_generated: "AI · подпись готова",
    ai_caption_failed: "AI · подпись не создана",
    ai_provider_error: "AI · ошибка провайдера",
    ai_test: "AI · проверка модели",
    schedule_published: "Расписание · опубликовано",
    schedule_empty: "Расписание · нет подходящего поста",
    schedule_source_missing: "Расписание · недоступный исходник пропущен",
    schedule_error: "Расписание · ошибка публикации",
    refill_error: "Воркер · ошибка пополнения",
    publish_now: "Очередь · ручная публикация",
    scan: "Источники · сбор постов",
  };
  return labels[kind] || kind;
}
