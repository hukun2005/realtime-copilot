/**
 * V2.2：截图采集服务（Electron 主进程侧）。
 *
 * 支持全屏（所有显示器，最多 maxImages 块）、当前显示器、框选区域三种方式；
 * 通过纯函数处理多显示器坐标与 DPI 映射，依赖可注入便于单元测试。
 * 不记录图片内容与密钥；截图仅保存在本地临时目录。
 */

import {
  SCREENSHOT_LIMITS,
  displayForPoint,
  fitDimensions,
  mapRegionToImageRect,
  screenshotErrorMessage,
  validateScreenshotImages,
  type PhysicalRect,
  type ScreenshotCapture,
  type ScreenshotDisplay,
  type ScreenshotImage,
  type ScreenshotLimits,
  type ScreenshotMode,
  type ScreenshotRegion,
} from '../shared/screenshot'

export interface NativeImageLike {
  getSize(): { width: number; height: number }
  crop(rect: PhysicalRect): NativeImageLike
  resize(options: { width?: number; height?: number; quality?: string }): NativeImageLike
  toPNG(): Buffer
  toJPEG(quality: number): Buffer
  isEmpty?(): boolean
}

export interface DesktopSourceLike {
  id: string
  display_id: string
  thumbnail: NativeImageLike
}

export interface ScreenshotCaptureDeps {
  listDisplays(): ScreenshotDisplay[]
  cursorPoint(): { x: number; y: number }
  getSources(thumbnailSize: { width: number; height: number }): Promise<DesktopSourceLike[]>
  selectRegion(display: ScreenshotDisplay, signal: AbortSignal): Promise<ScreenshotRegion | null>
  storeTemp(data: Buffer, extension: string): Promise<string>
  now(): number
  newId(): string
}

export class ScreenshotError extends Error {
  constructor(
    readonly code: string,
    message?: string,
  ) {
    super(message ?? screenshotErrorMessage(code))
    this.name = 'ScreenshotError'
  }
}

export class ScreenshotCancelledError extends ScreenshotError {
  constructor() {
    super('cancelled', screenshotErrorMessage('cancelled'))
    this.name = 'ScreenshotCancelledError'
  }
}

function assertNotCancelled(signal: AbortSignal): void {
  if (signal.aborted) throw new ScreenshotCancelledError()
}

export class ScreenshotCaptureService {
  constructor(
    private readonly deps: ScreenshotCaptureDeps,
    private readonly limits: ScreenshotLimits = SCREENSHOT_LIMITS,
  ) {}

  async capture(mode: ScreenshotMode, signal: AbortSignal, requestId?: string): Promise<ScreenshotCapture> {
    assertNotCancelled(signal)
    const captureRequestId = requestId ?? this.deps.newId()
    const displays = this.deps.listDisplays()
    if (displays.length === 0) throw new ScreenshotError('no_display')
    const cursor = this.deps.cursorPoint()

    let targets: ScreenshotDisplay[]
    let region: ScreenshotRegion | null = null
    if (mode === 'fullscreen') {
      targets = [...displays]
        .sort((left, right) => Number(right.primary) - Number(left.primary))
        .slice(0, this.limits.maxImages)
    } else if (mode === 'display') {
      const target = displayForPoint(displays, cursor)
      if (!target) throw new ScreenshotError('no_display')
      targets = [target]
    } else {
      const target = displayForPoint(displays, cursor)
      if (!target) throw new ScreenshotError('no_display')
      region = await this.deps.selectRegion(target, signal)
      assertNotCancelled(signal)
      if (!region) throw new ScreenshotCancelledError()
      if (
        region.width < this.limits.minRegionSize ||
        region.height < this.limits.minRegionSize ||
        region.width > target.width + 1 ||
        region.height > target.height + 1
      ) {
        throw new ScreenshotError('invalid_region')
      }
      targets = [target]
    }

    let sources: DesktopSourceLike[]
    try {
      sources = await this.deps.getSources({
        width: this.limits.maxWidth,
        height: this.limits.maxHeight,
      })
    } catch {
      assertNotCancelled(signal)
      throw new ScreenshotError('capture_failed')
    }
    assertNotCancelled(signal)
    if (sources.length === 0) throw new ScreenshotError('capture_source_missing')

    const images: ScreenshotImage[] = []
    let totalBytes = 0
    for (const target of targets) {
      assertNotCancelled(signal)
      const source =
        sources.find((item) => item.display_id === String(target.id)) ??
        sources.find((item) => item.display_id === '' && sources.length === 1) ??
        null
      if (!source || !source.thumbnail || source.thumbnail.isEmpty?.() === true) {
        throw new ScreenshotError('capture_source_missing')
      }
      let image = source.thumbnail
      const natural = image.getSize()
      if (natural.width <= 0 || natural.height <= 0) throw new ScreenshotError('empty_capture')
      if (region) {
        const rect = mapRegionToImageRect(
          { x: region.x, y: region.y, width: region.width, height: region.height },
          { x: target.x, y: target.y, width: target.width, height: target.height },
          natural,
        )
        if (!rect) throw new ScreenshotError('invalid_region')
        image = image.crop(rect)
      }
      const cropped = image.getSize()
      if (cropped.width <= 0 || cropped.height <= 0) throw new ScreenshotError('empty_capture')
      const fitted = fitDimensions(cropped.width, cropped.height, this.limits)
      if (fitted.width !== cropped.width || fitted.height !== cropped.height) {
        image = image.resize({ width: fitted.width, height: fitted.height, quality: 'best' })
      }
      const encoded = this.encode(image, this.limits)
      if (encoded.bytes > this.limits.maxImageBytes) throw new ScreenshotError('image_too_large')
      totalBytes += encoded.bytes
      if (totalBytes > this.limits.maxTotalBytes) throw new ScreenshotError('total_size_exceeded')
      assertNotCancelled(signal)
      const extension = encoded.mime === 'image/png' ? 'png' : 'jpg'
      let tempPath: string | undefined
      try {
        tempPath = await this.deps.storeTemp(encoded.data, extension)
      } catch {
        throw new ScreenshotError('temp_store_failed')
      }
      const size = image.getSize()
      images.push({
        id: `shot_${this.deps.newId()}`,
        displayId: target.id,
        width: size.width,
        height: size.height,
        dataUrl: `data:${encoded.mime};base64,${encoded.data.toString('base64')}`,
        bytes: encoded.bytes,
        ...(tempPath ? { tempPath } : {}),
      })
    }
    assertNotCancelled(signal)
    const validation = validateScreenshotImages(images, this.limits)
    if (!validation.ok) {
      const code = validation.errors.includes('total_size_exceeded')
        ? 'total_size_exceeded'
        : validation.errors.includes('image_too_large')
          ? 'image_too_large'
          : validation.errors.includes('too_many_images')
            ? 'total_size_exceeded'
            : 'empty_capture'
      throw new ScreenshotError(code)
    }
    return {
      requestId: captureRequestId,
      mode,
      capturedAt: this.deps.now(),
      images,
      previewDataUrl: images[0]?.dataUrl ?? '',
      totalBytes,
    }
  }

  /** 优先 PNG（代码/文字更清晰）；超过单图上限时退回 JPEG 并校验大小。 */
  private encode(image: NativeImageLike, limits: ScreenshotLimits): { data: Buffer; mime: string; bytes: number } {
    const png = image.toPNG()
    if (png.length <= limits.maxImageBytes) {
      return { data: png, mime: 'image/png', bytes: png.length }
    }
    const jpeg = image.toJPEG(82)
    if (jpeg.length <= limits.maxImageBytes) {
      return { data: jpeg, mime: 'image/jpeg', bytes: jpeg.length }
    }
    return { data: jpeg, mime: 'image/jpeg', bytes: jpeg.length }
  }
}
