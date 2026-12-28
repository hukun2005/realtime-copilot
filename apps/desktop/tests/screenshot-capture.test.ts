import { describe, expect, it } from 'vitest'
import {
  SCREENSHOT_LIMITS,
  displayForPoint,
  estimateDataUrlBytes,
  fitDimensions,
  isScreenshotMode,
  isTerminalScreenshotState,
  mapRegionToImageRect,
  regionFromDrag,
  screenshotErrorMessage,
  validateScreenshotImages,
  type ScreenshotDisplay,
  type ScreenshotRegion,
} from '../src/shared/screenshot'
import {
  ScreenshotCancelledError,
  ScreenshotCaptureService,
  ScreenshotError,
  type NativeImageLike,
  type ScreenshotCaptureDeps,
} from '../src/main/screenshot-capture'

interface FakeImageSpec {
  width: number
  height: number
  pngBytes?: number
  jpegBytes?: number
  empty?: boolean
}

class FakeImage implements NativeImageLike {
  crops: { x: number; y: number; width: number; height: number }[] = []
  resizes: { width?: number; height?: number }[] = []

  constructor(private readonly spec: FakeImageSpec) {}

  getSize() {
    return { width: this.spec.width, height: this.spec.height }
  }

  isEmpty() {
    return this.spec.empty === true
  }

  crop(rect: { x: number; y: number; width: number; height: number }): NativeImageLike {
    this.crops.push(rect)
    return new FakeImage({
      ...this.spec,
      width: rect.width,
      height: rect.height,
      pngBytes: this.spec.pngBytes,
      jpegBytes: this.spec.jpegBytes,
    })
  }

  resize(options: { width?: number; height?: number }): NativeImageLike {
    this.resizes.push({ width: options.width, height: options.height })
    return new FakeImage({
      ...this.spec,
      width: options.width ?? this.spec.width,
      height: options.height ?? this.spec.height,
    })
  }

  toPNG(): Buffer {
    const size = this.spec.pngBytes ?? Math.max(16, Math.floor((this.spec.width * this.spec.height) / 1000))
    return Buffer.alloc(size, 1)
  }

  toJPEG(): Buffer {
    const size = this.spec.jpegBytes ?? Math.max(12, Math.floor((this.spec.width * this.spec.height) / 2000))
    return Buffer.alloc(size, 2)
  }
}

function makeDisplays(): ScreenshotDisplay[] {
  return [
    { id: 1, x: 0, y: 0, width: 1920, height: 1080, scaleFactor: 1, primary: true, label: 'Primary' },
    { id: 2, x: 1920, y: 0, width: 2560, height: 1440, scaleFactor: 1.5, primary: false, label: 'Secondary' },
  ]
}

function makeDeps(overrides: Partial<ScreenshotCaptureDeps> = {}) {
  const displays = makeDisplays()
  const stored: { data: Buffer; extension: string }[] = []
  let id = 0
  const base: ScreenshotCaptureDeps = {
    listDisplays: () => displays,
    cursorPoint: () => ({ x: 2100, y: 100 }),
    getSources: async () => [
      {
        id: 'screen:1:0',
        display_id: '1',
        thumbnail: new FakeImage({ width: 1920, height: 1080 }),
      },
      {
        id: 'screen:2:0',
        display_id: '2',
        thumbnail: new FakeImage({ width: 3840, height: 2160 }),
      },
    ],
    selectRegion: async () => ({ displayId: 2, x: 100, y: 50, width: 400, height: 300 }),
    storeTemp: async (data, extension) => {
      stored.push({ data, extension })
      return `C:/temp/shot.${extension}`
    },
    now: () => 1_700_000_000_000,
    newId: () => `req_test_${++id}`,
    ...overrides,
  }
  return { deps: base, stored }
}

describe('screenshot shared helpers', () => {
  it('validates screenshot modes and maps states', () => {
    expect(isScreenshotMode('fullscreen')).toBe(true)
    expect(isScreenshotMode('region')).toBe(true)
    expect(isScreenshotMode('display')).toBe(true)
    expect(isScreenshotMode('unknown')).toBe(false)
    expect(isTerminalScreenshotState('completed')).toBe(true)
    expect(isTerminalScreenshotState('timeout')).toBe(true)
    expect(isTerminalScreenshotState('capturing')).toBe(false)
  })

  it('fits dimensions without upscaling and preserves aspect ratio', () => {
    expect(fitDimensions(1280, 720)).toEqual({ width: 1280, height: 720, scale: 1 })
    const fitted = fitDimensions(5120, 2880)
    expect(fitted.width).toBe(2560)
    expect(fitted.height).toBe(1440)
    expect(fitDimensions(0, 100).width).toBe(0)
  })

  it('maps DIP region to physical image rect across DPI scales and clamps bounds', () => {
    const display = { x: 1920, y: 0, width: 2560, height: 1440 }
    const rect = mapRegionToImageRect({ x: 100, y: 50, width: 400, height: 300 }, display, {
      width: 3840,
      height: 2160,
    })
    expect(rect).toEqual({ x: 150, y: 75, width: 600, height: 450 })
    const clamped = mapRegionToImageRect({ x: -100, y: -50, width: 5000, height: 5000 }, display, {
      width: 3840,
      height: 2160,
    })
    expect(clamped).toEqual({ x: 0, y: 0, width: 3840, height: 2160 })
    expect(mapRegionToImageRect({ x: 0, y: 0, width: 0, height: 10 }, display, { width: 3840, height: 2160 })).toBeNull()
  })

  it('selects the display containing the cursor and falls back to primary', () => {
    const displays = makeDisplays()
    expect(displayForPoint(displays, { x: 2100, y: 100 })?.id).toBe(2)
    expect(displayForPoint(displays, { x: 10, y: 10 })?.id).toBe(1)
    expect(displayForPoint(displays, { x: 99999, y: 99999 })?.id).toBe(1)
  })

  it('normalizes drag rectangles and validates image data URLs/sizes', () => {
    expect(regionFromDrag({ x: 100, y: 80 }, { x: 20, y: 30 })).toEqual({ x: 20, y: 30, width: 80, height: 50 })
    const tiny = 'data:image/png;base64,AAAA'
    expect(estimateDataUrlBytes(tiny)).toBe(3)
    expect(validateScreenshotImages([{ dataUrl: tiny, bytes: 3, width: 10, height: 10 }]).ok).toBe(true)
    const invalid = validateScreenshotImages([{ dataUrl: 'not-an-image', bytes: 0 }])
    expect(invalid.ok).toBe(false)
    expect(invalid.errors).toContain('invalid_image_data')
    const tooLarge = validateScreenshotImages(
      [{ dataUrl: tiny, bytes: SCREENSHOT_LIMITS.maxImageBytes + 1 }],
    )
    expect(tooLarge.errors).toContain('image_too_large')
    expect(validateScreenshotImages([]).errors).toContain('no_images')
    expect(
      validateScreenshotImages([{ dataUrl: tiny, bytes: 4 }], {
        ...SCREENSHOT_LIMITS,
        maxImageBytes: 4,
        maxTotalBytes: 3,
      }).errors,
    ).toContain('total_size_exceeded')
  })

  it('provides explicit user-facing error messages', () => {
    expect(screenshotErrorMessage('invalid_region')).toContain('框选区域')
    expect(screenshotErrorMessage('unknown_code')).toContain('unknown_code')
  })
})

describe('ScreenshotCaptureService', () => {
  it('captures all displays in fullscreen mode sorted primary first', async () => {
    const { deps, stored } = makeDeps()
    const service = new ScreenshotCaptureService(deps)
    const capture = await service.capture('fullscreen', new AbortController().signal, 'req_fixed')
    expect(capture.requestId).toBe('req_fixed')
    expect(capture.mode).toBe('fullscreen')
    expect(capture.images.map((image) => image.displayId)).toEqual([1, 2])
    expect(capture.images[0]?.width).toBe(1920)
    expect(capture.images[1]?.width).toBe(2560)
    expect(capture.images[1]?.height).toBe(1440)
    expect(stored).toHaveLength(2)
    expect(capture.previewDataUrl.startsWith('data:image/png;base64,')).toBe(true)
    expect(capture.totalBytes).toBeGreaterThan(0)
  })

  it('captures the current display where the cursor is located', async () => {
    const { deps } = makeDeps()
    const service = new ScreenshotCaptureService(deps)
    const capture = await service.capture('display', new AbortController().signal)
    expect(capture.images).toHaveLength(1)
    expect(capture.images[0]?.displayId).toBe(2)
  })

  it('crops selected region with DPI scaling applied', async () => {
    const crops: { x: number; y: number; width: number; height: number }[] = []
    const { deps } = makeDeps({
      getSources: async () => [
        {
          id: 'screen:2:0',
          display_id: '2',
          thumbnail: {
            getSize: () => ({ width: 3840, height: 2160 }),
            isEmpty: () => false,
            crop: (rect: { x: number; y: number; width: number; height: number }) => {
              crops.push(rect)
              return new FakeImage({ width: rect.width, height: rect.height, pngBytes: 120 })
            },
            resize() {
              return this
            },
            toPNG: () => Buffer.alloc(120, 1),
            toJPEG: () => Buffer.alloc(60, 2),
          } as NativeImageLike,
        },
      ],
    })
    const service = new ScreenshotCaptureService(deps)
    const capture = await service.capture('region', new AbortController().signal)
    expect(crops).toEqual([{ x: 150, y: 75, width: 600, height: 450 }])
    expect(capture.images[0]?.width).toBe(600)
    expect(capture.images[0]?.height).toBe(450)
  })

  it('rejects invalid region selection and treats cancel as cancelled', async () => {
    const tooSmall = makeDeps({
      selectRegion: async () => ({ displayId: 2, x: 10, y: 10, width: 2, height: 2 }),
    })
    await expect(new ScreenshotCaptureService(tooSmall.deps).capture('region', new AbortController().signal)).rejects.toMatchObject({
      code: 'invalid_region',
    })
    const cancelled = makeDeps({ selectRegion: async () => null })
    await expect(new ScreenshotCaptureService(cancelled.deps).capture('region', new AbortController().signal)).rejects.toBeInstanceOf(
      ScreenshotCancelledError,
    )
  })

  it('cancels when signal is aborted before or during capture', async () => {
    const { deps } = makeDeps()
    const service = new ScreenshotCaptureService(deps)
    const aborted = new AbortController()
    aborted.abort()
    await expect(service.capture('display', aborted.signal)).rejects.toBeInstanceOf(ScreenshotCancelledError)
    const slowDeps = makeDeps({
      selectRegion: (_display, signal) =>
        new Promise<ScreenshotRegion | null>((resolve) => {
          signal.addEventListener('abort', () => resolve(null))
        }),
    })
    const slowService = new ScreenshotCaptureService(slowDeps.deps)
    const abortSlow = new AbortController()
    const slowPromise = slowService.capture('region', abortSlow.signal, 'req_mid')
    abortSlow.abort()
    await expect(slowPromise).rejects.toBeInstanceOf(ScreenshotCancelledError)
  })

  it('returns clear errors for missing display/source and empty capture', async () => {
    const noDisplay = makeDeps({ listDisplays: () => [] })
    await expect(new ScreenshotCaptureService(noDisplay.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'no_display',
    })
    const noSource = makeDeps({ getSources: async () => [] })
    await expect(new ScreenshotCaptureService(noSource.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'capture_source_missing',
    })
    const emptySource = makeDeps({
      getSources: async () => [
        { id: 'x', display_id: '2', thumbnail: new FakeImage({ width: 0, height: 0, empty: true }) },
      ],
    })
    await expect(new ScreenshotCaptureService(emptySource.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'capture_source_missing',
    })
    const throwingSources = makeDeps({
      getSources: async () => {
        throw new Error('permission denied')
      },
    })
    await expect(new ScreenshotCaptureService(throwingSources.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'capture_failed',
    })
  })

  it('enforces image size, total size, temp store failures and fullscreen image cap', async () => {
    const huge = makeDeps({
      getSources: async () => [
        {
          id: 'x',
          display_id: '2',
          thumbnail: new FakeImage({
            width: 2560,
            height: 1440,
            pngBytes: SCREENSHOT_LIMITS.maxImageBytes + 10,
            jpegBytes: SCREENSHOT_LIMITS.maxImageBytes + 20,
          }),
        },
      ],
    })
    await expect(new ScreenshotCaptureService(huge.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'image_too_large',
    })

    const jpegFallback = makeDeps({
      getSources: async () => [
        {
          id: 'x',
          display_id: '2',
          thumbnail: new FakeImage({
            width: 2560,
            height: 1440,
            pngBytes: SCREENSHOT_LIMITS.maxImageBytes + 10,
            jpegBytes: 1024,
          }),
        },
      ],
    })
    const fallbackCapture = await new ScreenshotCaptureService(jpegFallback.deps).capture(
      'display',
      new AbortController().signal,
    )
    expect(fallbackCapture.previewDataUrl.startsWith('data:image/jpeg;base64,')).toBe(true)

    const totalOverflow = makeDeps({
      getSources: async () => [
        { id: '1', display_id: '1', thumbnail: new FakeImage({ width: 100, height: 100, pngBytes: 4_000_000 }) },
        { id: '2', display_id: '2', thumbnail: new FakeImage({ width: 100, height: 100, pngBytes: 4_000_000 }) },
        { id: '3', display_id: '3', thumbnail: new FakeImage({ width: 100, height: 100, pngBytes: 5_000_000 }) },
      ],
      listDisplays: () => [
        ...makeDisplays(),
        { id: 3, x: 4480, y: 0, width: 1920, height: 1080, scaleFactor: 1, primary: false },
      ],
    })
    await expect(
      new ScreenshotCaptureService(totalOverflow.deps).capture('fullscreen', new AbortController().signal),
    ).rejects.toMatchObject({ code: 'total_size_exceeded' })

    const tempFail = makeDeps({
      storeTemp: async () => {
        throw new Error('disk full')
      },
    })
    await expect(new ScreenshotCaptureService(tempFail.deps).capture('display', new AbortController().signal)).rejects.toMatchObject({
      code: 'temp_store_failed',
    })

    const manyDisplays = Array.from({ length: 6 }, (_, index) => ({
      id: index + 1,
      x: index * 1920,
      y: 0,
      width: 1920,
      height: 1080,
      scaleFactor: 1,
      primary: index === 0,
    }))
    const many = makeDeps({
      listDisplays: () => manyDisplays,
      getSources: async () =>
        manyDisplays.map((display) => ({
          id: `s${display.id}`,
          display_id: String(display.id),
          thumbnail: new FakeImage({ width: 800, height: 600, pngBytes: 100 }),
        })),
    })
    const manyCapture = await new ScreenshotCaptureService(many.deps).capture('fullscreen', new AbortController().signal)
    expect(manyCapture.images).toHaveLength(SCREENSHOT_LIMITS.maxImages)
  })

  it('surfaces ScreenshotError instances with codes', () => {
    const error = new ScreenshotError('timeout')
    expect(error.code).toBe('timeout')
    expect(error.message).toContain('超时')
  })
})
