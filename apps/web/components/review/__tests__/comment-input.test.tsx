import * as React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, act, waitFor } from "@testing-library/react";
import { CommentInput, type CommentDraft } from "../comment-input";
import { useReviewStore } from "@/stores/review-store";

vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

vi.mock("../review-provider", () => ({
  useReview: () => ({ pauseVideo: vi.fn() }),
}));

vi.mock("@/hooks/use-drawing", () => ({
  useDrawing: () => ({
    clear: vi.fn(),
    undo: vi.fn(),
    getJSON: () => ({ objects: [] }),
  }),
}));

function setup() {
  const onSubmit = vi.fn().mockResolvedValue(undefined);
  render(
    <CommentInput
      assetId="a1"
      projectId="p1"
      assetType="video"
      onSubmit={onSubmit}
    />,
  );
  return onSubmit;
}

function setPlayhead(time: number) {
  act(() => {
    useReviewStore.setState({ playheadTime: time });
  });
}

async function typeAndSend(text: string) {
  fireEvent.change(screen.getByRole("textbox"), { target: { value: text } });
  // A marked range posts as a cut ("Add cut"); otherwise it's a plain send
  fireEvent.click(screen.queryByRole("button", { name: "Add cut" }) ?? screen.getByTitle("Send (Enter)"));
}

describe("CommentInput range comments", () => {
  beforeEach(() => {
    localStorage.clear();
    useReviewStore.setState({
      playheadTime: 0,
      rangeStart: null,
      rangeEnd: null,
      isDrawingMode: false,
      pendingAnnotation: null,
    });
  });

  it("submits point comment when no range set (existing behavior)", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    await typeAndSend("point note");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "point note", timecodeStart: 12, timecodeEnd: undefined, visibility: "internal" }),
      ),
    );
  });

  it("submits range when in-point set then playhead scrubbed forward", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    setPlayhead(18);
    await typeAndSend("cut this section");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "cut this section", timecodeStart: 12, timecodeEnd: 18, visibility: "internal", isCut: true }),
      ),
    );
    // range resets after submit — chip back in point mode
    await waitFor(() =>
      expect(screen.getByTitle("Set range start (I)")).toBeTruthy(),
    );
  });

  it("swaps start/end when playhead scrubbed backward past in-point", async () => {
    const onSubmit = setup();
    setPlayhead(18);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    setPlayhead(12);
    await typeAndSend("cut this");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "cut this", timecodeStart: 12, timecodeEnd: 18, visibility: "internal", isCut: true }),
      ),
    );
  });

  it("degrades to point comment when in-point equals playhead", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    await typeAndSend("same spot");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "same spot", timecodeStart: 12, timecodeEnd: undefined, visibility: "internal" }),
      ),
    );
  });

  it("clearing the range restores point-comment behavior", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    setPlayhead(18);
    fireEvent.click(screen.getByTitle("Clear range"));
    await typeAndSend("just here");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "just here", timecodeStart: 18, timecodeEnd: undefined, visibility: "internal" }),
      ),
    );
  });

  it("uses a frozen out-point (O key path) even after the playhead moves on", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    act(() => {
      useReviewStore.getState().setRangeEnd(18); // what the O shortcut does
    });
    setPlayhead(40); // playhead keeps moving; frozen out-point must win
    await typeAndSend("frozen out");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "frozen out", timecodeStart: 12, timecodeEnd: 18, visibility: "internal", isCut: true }),
      ),
    );
  });

  it("out-point alone anchors a range back to the playhead", async () => {
    const onSubmit = setup();
    setPlayhead(20);
    act(() => {
      useReviewStore.getState().setRangeEnd(20); // O pressed with no in-point
    });
    setPlayhead(8); // scrub back — in-point follows playhead
    await typeAndSend("o first");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "o first", timecodeStart: 8, timecodeEnd: 20, visibility: "internal", isCut: true }),
      ),
    );
  });

  it("detaching the timecode also clears the range", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    fireEvent.click(screen.getByTitle("Set range start (I)"));
    fireEvent.click(screen.getByTitle("Detach timecode"));
    await typeAndSend("no time");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "no time", timecodeStart: undefined, timecodeEnd: undefined, visibility: "internal" }),
      ),
    );
  });

  it("restores and persists the last-used visibility", async () => {
    localStorage.setItem("ff-comment-visibility", "public");
    const onSubmit = setup();

    fireEvent.click(await screen.findByRole("button", { name: /Everyone/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Team only/ }));

    expect(localStorage.getItem("ff-comment-visibility")).toBe("internal");
    await typeAndSend("team note");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "team note", timecodeStart: undefined, timecodeEnd: undefined, visibility: "internal" }),
      ),
    );
  });

  it("posts an I/O range as a cut; the note is optional", async () => {
    const onSubmit = setup();
    act(() => {
      useReviewStore.setState({ rangeStart: 6.8, rangeEnd: 9 });
    });
    // The chip reads the player clock (SMPTE timecode by default)
    expect(
      screen.getAllByText((_, el) => /^00:00:06:\d\d–00:00:09:00$/.test(el?.textContent ?? "")).length,
    ).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: "Add cut" }));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "", timecodeStart: 6.8, timecodeEnd: 9, isCut: true }),
      ),
    );
  });

  it("Enter outside the comment box adds the marked cut once", async () => {
    const onSubmit = setup();
    act(() => {
      useReviewStore.setState({ rangeStart: 6.8, rangeEnd: 9 });
    });
    fireEvent.keyDown(document.body, { key: "Enter" });
    fireEvent.keyDown(document.body, { key: "Enter", repeat: true });
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({ body: "", timecodeStart: 6.8, timecodeEnd: 9, isCut: true }),
      ),
    );
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("leaves Enter to a focused control, like a popover option", () => {
    const onSubmit = setup();
    act(() => {
      useReviewStore.setState({ rangeStart: 6.8, rangeEnd: 9 });
    });
    const option = document.createElement("button");
    document.body.appendChild(option);
    const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    option.dispatchEvent(event);
    option.remove();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
  });

  it("a point comment is never a cut", async () => {
    const onSubmit = setup();
    setPlayhead(12);
    await typeAndSend("nice");
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ body: "nice", isCut: undefined })),
    );
  });
});

describe("CommentInput attachments", () => {
  it("takes dropped files and shows upload progress while posting", async () => {
    URL.createObjectURL = vi.fn(() => "blob:preview");
    URL.revokeObjectURL = vi.fn();
    let draft: CommentDraft | undefined;
    let finish = () => {};
    const onSubmit = vi.fn((d: CommentDraft) => {
      draft = d;
      return new Promise<void>((resolve) => (finish = resolve));
    });
    render(<CommentInput assetId="a1" projectId="p1" assetType="video" onSubmit={onSubmit} />);
    const image = new File(["x".repeat(100)], "still.png", { type: "image/png" });
    const video = new File(["x".repeat(300)], "clip.mp4", { type: "video/mp4" });

    fireEvent.drop(screen.getByRole("textbox"), { dataTransfer: { files: [image, video], types: ["Files"] } });
    await typeAndSend("see refs");
    await waitFor(() => expect(draft?.attachments).toEqual([image, video]));

    act(() => {
      draft!.onAttachmentProgress!(0, 1);
      draft!.onAttachmentProgress!(1, 0.5);
    });
    // Weighted by size: (100 + 150) / 400
    expect(screen.getByTitle("Send (Enter)").textContent).toBe("62%");
    expect(screen.getByText("50%")).toBeTruthy();

    await act(async () => finish());
    expect(screen.getByTitle("Send (Enter)").textContent).toBe("");
  });
});

describe("CommentInput keyboard submission", () => {
  beforeEach(() => {
    localStorage.clear();
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      configurable: true,
      value: vi.fn().mockReturnValue({ matches: false }),
    });
  });

  it("submits on desktop Enter but ignores Shift+Enter, IME composition/229, and touch keyboards", async () => {
    const onSubmit = setup();
    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, { target: { value: "Check cut timing" } });

    // Shift+Enter inserts a newline instead of submitting
    fireEvent.keyDown(textarea, { key: "Enter", shiftKey: true });
    expect(onSubmit).not.toHaveBeenCalled();

    // IME composition Enter (standard and Safari/Vietnamese keyCode 229) must not submit
    fireEvent.keyDown(textarea, { key: "Enter", isComposing: true });
    fireEvent.keyDown(textarea, { key: "Enter", keyCode: 229 });
    expect(onSubmit).not.toHaveBeenCalled();

    // Coarse pointer (touch keyboard) Return must not submit
    (window.matchMedia as ReturnType<typeof vi.fn>).mockReturnValue({ matches: true });
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).not.toHaveBeenCalled();

    // Desktop fine pointer plain Enter submits
    (window.matchMedia as ReturnType<typeof vi.fn>).mockReturnValue({ matches: false });
    fireEvent.keyDown(textarea, { key: "Enter" });
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ body: "Check cut timing" })),
    );
  });
});
