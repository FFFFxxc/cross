type Overview = {
  worker: { state: string; heartbeatAt: string | null; lastError?: string | null };
  scheduler: { state: string; heartbeatAt: string | null; lastError: string | null };
  queue: Record<string, number>;
  settings: { freshDays: number; minReactions: number; minViews: number };
};

export function StatusCards({ overview }: { overview: Overview }) {
  const labels = {
    active: "Работает",
    delayed: "Задержка",
    error: "Ошибка",
    offline: "Не в сети",
  } as Record<string, string>;
  const { freshDays, minReactions, minViews } = overview.settings;
  const filters = [
    minReactions ? "Реакций от " + minReactions : "",
    minViews ? "Просмотров от " + minViews : "",
  ].filter(Boolean);
  return (
    <div className="status-grid">
      <article className="status-card"><p>В очереди</p><strong>{overview.queue.pending || 0}</strong></article>
      <article className="status-card"><p>Опубликовано</p><strong>{overview.queue.published || 0}</strong></article>
      {([["Сервис публикаций", overview.worker], ["Расписание", overview.scheduler]] as const).map(([name, service]) => (
        <article className="service-row" key={name}>
          <p>{name}</p>
          <strong className={service.state}>{labels[service.state] || service.state}</strong>
          {service.heartbeatAt && <small>Связь в {new Date(service.heartbeatAt).toLocaleTimeString("ru-RU", { timeZone: "Europe/Moscow" })} МСК</small>}
          {service.lastError && <small className="error">{service.lastError}</small>}
        </article>
      ))}
      <p className="thresholds">Свежесть: {freshDays} дн. · {filters.join(" · ") || "Без ограничений по просмотрам и реакциям"}</p>
    </div>
  );
}
