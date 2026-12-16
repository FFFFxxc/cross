// @vitest-environment jsdom

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { QueueCard } from "./queue-card";

const item = {
  id: "item-1",
  source: "animeworldmem",
  postKey: "message:1",
  messageIds: [1],
  mediaKind: "video",
  score: 900,
  publishedAt: "2026-08-25T12:00:00.000Z",
  status: "pending",
  captionExcerpt: "Сильный аниме-пост",
  viewsCount: 12_500,
  reactionsCount: 430,
  forwardsCount: 55,
  metricsKnown: true,
  hasPreview: true,
  aiCaption: null,
  aiCaptionStatus: "not_needed",
  aiCaptionProvider: null,
  aiCaptionError: null,
  error: null,
};

afterEach(() => vi.restoreAllMocks());

describe("QueueCard", () => {
  it("blocks cached AI for edits, including pictures", () => {
    render(<QueueCard item={{ ...item, source: "anime_edit_videoo", mediaKind: "image", captionExcerpt: "", aiCaption: "Старый текст" }} onChanged={vi.fn()} />);
    expect(screen.queryByText("Старый текст")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Сгенерировать/ })).not.toBeInTheDocument();
    expect(screen.getByText(/AI отключён/)).toBeInTheDocument();
  });

  it("keeps hashtags under the generated line and asks before skipping", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const fetch = vi.spyOn(globalThis, "fetch");
    render(<QueueCard item={{ ...item, mediaKind: "image", captionExcerpt: "#аниме", aiCaption: "Шутка", aiCaptionStatus: "generated" }} onChanged={vi.fn()} />);
    expect(screen.getByRole("heading")).toHaveTextContent("Шутка #аниме");
    fireEvent.click(screen.getByRole("button", { name: "Пропустить" }));
    expect(confirm).toHaveBeenCalledOnce();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("renders preview, caption, metrics, source and actions", () => {
    render(<QueueCard item={item} onChanged={vi.fn()} />);
    expect(screen.getByRole("img", { name: /сильный аниме-пост/i })).toHaveAttribute(
      "src",
      expect.stringContaining("/api/queue/item-1/preview"),
    );
    expect(screen.getByText("Сильный аниме-пост")).toBeInTheDocument();
    expect(screen.getByText("12 500")).toBeInTheDocument();
    expect(screen.getByText("430")).toBeInTheDocument();
    expect(screen.getByText("animeworldmem")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Опубликовать" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Пропустить" })).toBeEnabled();
  });

  it("offers the same manual actions for a candidate", () => {
    render(<QueueCard item={{ ...item, status: "candidate" }} onChanged={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Опубликовать" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Пропустить" })).toBeEnabled();
  });

  it("disables publish immediately and shows worker wait state", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ action: { id: "action-1", status: "pending" } }), {
        status: 202,
        headers: { "content-type": "application/json" },
      }),
    );
    render(<QueueCard item={item} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Опубликовать" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Ожидает бота" })).toBeDisabled());
  });

  it("uses a placeholder when preview is absent", () => {
    render(<QueueCard item={{ ...item, hasPreview: false }} onChanged={vi.fn()} />);
    expect(screen.getByText("Видео")).toBeInTheDocument();
  });

  it("shows a generated caption in advance and can request regeneration", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ item: { id: "item-1" } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    render(<QueueCard item={{
      ...item,
      captionExcerpt: "",
      aiCaption: "Когда сенсей опять всё понял",
      aiCaptionStatus: "generated",
      aiCaptionProvider: "1:vision",
    }} onChanged={vi.fn()} />);
    expect(screen.getAllByText("Когда сенсей опять всё понял")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Сгенерировать заново" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/queue/item-1/ai-caption",
      expect.objectContaining({ method: "POST" }),
    ));

    fireEvent.click(screen.getByRole("button", { name: "Убрать AI-подпись" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/queue/item-1/ai-caption",
      expect.objectContaining({ method: "DELETE" }),
    ));
  });
});
