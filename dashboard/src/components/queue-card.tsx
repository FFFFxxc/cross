"use client";

import Image from "next/image";

import { api } from "@/lib/client-api";
import { ActionButton } from "./action-button";

export type DashboardQueueItem = {
  id: string;
  source: string;
  postKey: string;
  messageIds: number[];
  mediaKind: string;
  contentCategory?: string;
  score: number;
  publishedAt: string;
  status: string;
  captionExcerpt: string;
  viewsCount: number;
  reactionsCount: number;
  forwardsCount: number;
  metricsKnown: boolean;
  hasPreview: boolean;
  aiCaption: string | null;
  aiCaptionStatus: string;
  aiCaptionProvider: string | null;
  aiCaptionError: string | null;
  error: string | null;
};

function number(value: number) {
  return new Intl.NumberFormat("ru-RU").format(value).replaceAll(" ", " ");
}

function metric(value: number, known: boolean) {
  return known ? number(value) : "Нет данных";
}

function pollAction(id: string, onChanged: () => void) {
  let attempts = 0;
  const tick = async () => {
    if (++attempts > 60) { onChanged(); return; }
    try {
      const result = await api<{ action: { status: string } }>(`/api/actions/${id}`);
      if (result.action.status === "completed" || result.action.status === "failed") {
        onChanged();
        return;
      }
      window.setTimeout(tick, 3000);
    } catch {
      window.setTimeout(tick, 5000);
    }
  };
  window.setTimeout(tick, 3000);
}

export function QueueCard({ item, onChanged }: { item: DashboardQueueItem; onChanged: () => void }) {
  async function publish() {
    const result = await api<{ action: { id: string } }>(`/api/queue/${item.id}/publish`, {
      method: "POST",
    });
    pollAction(result.action.id, onChanged);
  }

  async function skip() {
    await api(`/api/queue/${item.id}/skip`, { method: "POST" });
    onChanged();
  }

  async function retry() {
    const result = await api<{ action: { id: string } }>(`/api/queue/${item.id}/retry`, {
      method: "POST",
    });
    pollAction(result.action.id, onChanged);
  }

  async function regenerateCaption() {
    await api(`/api/queue/${item.id}/ai-caption`, { method: "POST" });
    onChanged();
  }

  async function removeCaption() {
    await api(`/api/queue/${item.id}/ai-caption`, { method: "DELETE" });
    onChanged();
  }

  const editable = ["candidate", "pending"].includes(item.status);
  const blocked = item.source.trim().replace(/^@+/, "").toLowerCase() === "anime_edit_videoo";
  const sourceText = item.captionExcerpt.trim();
  const tagsOnly = item.mediaKind === "image" && item.contentCategory !== "news"
    && /^#[\p{L}\p{N}_]+(?:\s+#[\p{L}\p{N}_]+)*$/u.test(sourceText);
  const hasOriginal = Boolean(sourceText) && !tagsOnly;
  const generating = ["manual", "processing"].includes(item.aiCaptionStatus);
  const caption = (blocked || hasOriginal) && item.status !== "published" ? null : item.aiCaption;
  const title = [caption, sourceText].filter(Boolean).join("\n\n") || "Публикация без подписи";
  const media = item.mediaKind === "video" ? "Видео" : item.mediaKind === "image" ? "Картинка" : "Пост";
  const statuses: Record<string, string> = {
    pending: "В очереди", candidate: "Кандидат", processing: "Публикуется",
    failed: "Ошибка", ambiguous: "Нужна проверка", published: "Опубликовано",
    skipped: "Пропущено", expired: "Устарело",
  };
  function captionNote() {
    if (caption) return item.aiCaptionProvider;
    if (!editable) return null;
    if (blocked) return "Для этого источника AI отключён";
    if (hasOriginal) return "Сохранён текст автора";
    if (generating) return item.aiCaptionStatus === "manual" ? "Подпись в очереди" : "Нейросеть готовит подпись…";
    if (item.aiCaptionStatus === "dismissed") return "AI-подпись убрана";
    if (!item.hasPreview) return "Для генерации нужно превью";
    if (tagsOnly) return "В исходнике только хештеги";
    return null;
  }
  const note = captionNote();
  return (
    <article className="queue-card" aria-label={item.source + ": " + title}>
      <div className="preview">
        {item.hasPreview ? (
          <Image
            src={`/api/queue/${item.id}/preview`}
            alt={title}
            fill
            sizes="(max-width: 700px) 100vw, 33vw"
            unoptimized
          />
        ) : (
          <span>Нет превью</span>
        )}
      </div>
      <div className="queue-body">
        <div className="badges">
          <span>{media}</span><span>{statuses[item.status] || item.status}</span>
          {caption && <span className="ai-label">AI-подпись</span>}
        </div>
        <h2>{title}</h2>
        <p className="source">{item.source}</p>
        {note && <p className="ai-caption-status" role="status">{note}</p>}
        {!blocked && item.aiCaptionError && <p className="error">AI: {item.aiCaptionError}</p>}
        <dl className="metrics">
          <div><dt>Просмотры</dt><dd>{metric(item.viewsCount, item.metricsKnown)}</dd></div>
          <div><dt>Реакции</dt><dd>{metric(item.reactionsCount, item.metricsKnown)}</dd></div>
          <div><dt>Репосты</dt><dd>{metric(item.forwardsCount, item.metricsKnown)}</dd></div>
        </dl>
        <p className="date">{new Date(item.publishedAt).toLocaleString("ru-RU")}</p>
        {item.error ? <p className="error">{item.error}</p> : null}
        <div className="actions">
          {editable ? (
            <>
              <ActionButton label="Опубликовать" pendingLabel="Ожидает бота" className="primary" waitForWorker onAction={publish} />
              <ActionButton label="Пропустить" pendingLabel="Пропускаю…" confirmText="Пропустить пост? Он больше не выйдет по расписанию." onAction={skip} />
              {!blocked && !hasOriginal && item.hasPreview && !generating && (
                <ActionButton label={caption ? "Сгенерировать заново" : "Сгенерировать подпись"} pendingLabel="Ставлю в очередь…" onAction={regenerateCaption} />
              )}
              {caption ? (
                <ActionButton label="Убрать AI-подпись" pendingLabel="Убираю…" onAction={removeCaption} />
              ) : null}
            </>
          ) : null}
          {item.status === "failed" || item.status === "ambiguous" ? (
            <ActionButton label="Повторить" pendingLabel="Ожидает бота" waitForWorker onAction={retry} />
          ) : null}
        </div>
      </div>
    </article>
  );
}
