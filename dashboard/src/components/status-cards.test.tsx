// @vitest-environment jsdom

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { StatusCards } from "./status-cards";

describe("StatusCards", () => {
  it("renders error state and visible error messages for worker and scheduler", () => {
    render(
      <StatusCards
        overview={{
          worker: {
            state: "error",
            heartbeatAt: "2026-11-30T16:00:00Z",
            lastError: "ConnectionError: Telegram-сессия отключена и переподключается",
          },
          scheduler: {
            state: "error",
            heartbeatAt: "2026-11-30T16:00:00Z",
            lastError: "PeerIdInvalidError: ForwardMessagesRequest",
          },
          queue: { pending: 18, published: 394 },
          settings: { freshDays: 25, minReactions: 0, minViews: 0 },
        }}
      />,
    );

    expect(screen.getAllByText("Ошибка")).toHaveLength(2);
    expect(
      screen.getByText("ConnectionError: Telegram-сессия отключена и переподключается"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("PeerIdInvalidError: ForwardMessagesRequest"),
    ).toBeInTheDocument();
  });
});
