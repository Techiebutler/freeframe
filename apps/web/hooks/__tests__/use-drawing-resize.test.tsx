/**
 * Marks stay on the thing they were drawn on when the picture changes size under
 * them. They kept their pixels, while the size saved with them was the new one,
 * so the saved drawing landed somewhere else on the frame.
 */
import { act, render, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

type Mark = { left: number; top: number }
const { canvases } = vi.hoisted(() => ({ canvases: [] as FakeCanvas[] }))
interface FakeCanvas { width: number; height: number; view: number[]; marks: Mark[] }

vi.mock('fabric', () => {
  class Canvas {
    width = 0; height = 0; view = [1, 0, 0, 1, 0, 0]; marks: Mark[] = []; isDrawingMode = false
    constructor(public lowerCanvasEl: HTMLCanvasElement) { canvases.push(this as never) }
    setDimensions({ width, height }: { width: number; height: number }) { this.width = width; this.height = height }
    setViewportTransform(view: number[]) { this.view = view }
    getObjects() { return this.marks }
    toJSON() { return { objects: this.marks.map((m) => ({ ...m })) } }
    clear() { this.marks = [] }
    renderAll() {} discardActiveObject() {} dispose() {} on() { return () => {} }
  }
  class PencilBrush { color = ''; width = 0 }
  return { Canvas, PencilBrush }
})

import { useDrawing } from '../use-drawing'
import { useReviewStore } from '@/stores/review-store'

let drawing: ReturnType<typeof useDrawing>
function Harness() {
  drawing = useDrawing()
  return <canvas ref={drawing.canvasRef} />
}

/** Where a mark is on the picture, as fractions, both as shown and as saved. */
const shown = (c: FakeCanvas) => [(c.marks[0].left * c.view[0]) / c.width, (c.marks[0].top * c.view[3]) / c.height]
const saved = () => {
  const json = drawing.getJSON() as { objects: Mark[]; _canvasWidth: number; _canvasHeight: number }
  return [json.objects[0].left / json._canvasWidth, json.objects[0].top / json._canvasHeight]
}

describe('a drawing while the picture changes size', () => {
  let canvas: FakeCanvas
  beforeEach(async () => {
    canvases.length = 0
    useReviewStore.setState({ isDrawingMode: true })
    render(<Harness />)
    await waitFor(() => expect(canvases).toHaveLength(1))
    canvas = canvases[0]
    act(() => drawing.resize(800, 400))
  })

  it('keeps the mark in its place, on screen and saved', () => {
    canvas.marks.push({ left: 200, top: 100 })
    act(() => drawing.resize(400, 200))
    expect(shown(canvas)).toEqual([0.25, 0.25])
    expect(saved()).toEqual([0.25, 0.25])
    act(() => drawing.resize(1200, 600))
    expect(shown(canvas)).toEqual([0.25, 0.25])
    expect(saved()).toEqual([0.25, 0.25])
  })

  it('starts afresh at the size on screen while nothing is drawn', () => {
    act(() => drawing.resize(400, 200))
    canvas.marks.push({ left: 100, top: 50 })
    expect(canvas.view).toEqual([1, 0, 0, 1, 0, 0])
    expect(saved()).toEqual([0.25, 0.25])
  })

  it('ignores a moment without any size', () => {
    canvas.marks.push({ left: 200, top: 100 })
    act(() => drawing.resize(0, 0))
    expect([canvas.width, canvas.height]).toEqual([800, 400])
    expect(saved()).toEqual([0.25, 0.25])
  })
})
