import AppKit
import CoreGraphics
import CoreImage
import CoreImage.CIFilterBuiltins
import CryptoKit
import Foundation
import ImageIO
import UniformTypeIdentifiers
import Vision

// MARK: - JSON Models

struct OCRTextBox: Codable {
    let text: String
    let confidence: Float
    let kind: String // "text" | "qrcode"
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct ScanOutput: Codable {
    let ok: Bool
    let error: String?
    let width: Int
    let height: Int
    let size_bytes: Int
    let md5: String
    let dhash: String
    let detections: [OCRTextBox]
}

struct MaskBoxSpec: Codable {
    let x: Double
    let y: Double
    let w: Double
    let h: Double
    let style: String?
    let label: String?
}

struct ProcessInput: Codable {
    let input_path: String
    let output_path: String
    let seed: UInt64?
    let anti_dup_strength: String? // "none" | "light" | "medium" | "strong"
    let filter_preset: String?     // "none" | "warm_clean" | "creamy_film" | "cool_clear"
    let mask_style: String?        // "frosted_blur" | "tape_pill" | "emoji_sticker" | "soft_mosaic"
    let sticker_text: String?
    let max_bytes: Int?
    let boxes: [MaskBoxSpec]?
}

struct ProcessOutput: Codable {
    let ok: Bool
    let error: String?
    let width: Int
    let height: Int
    let size_bytes: Int
    let before_md5: String
    let after_md5: String
    let before_dhash: String
    let after_dhash: String
    let hamming_distance: Int
}

// MARK: - Deterministic RNG

struct SplitMix64 {
    var state: UInt64
    init(seed: UInt64) {
        self.state = seed == 0 ? 0x9E3779B97F4A7C15 : seed
    }
    mutating func next() -> UInt64 {
        state &+= 0x9E3779B97F4A7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58476D1CE4E5B9
        z = (z ^ (z >> 27)) &* 0x94D049BB133111EB
        return z ^ (z >> 31)
    }
    mutating func nextDouble(min: Double, max: Double) -> Double {
        let unit = Double(next() >> 11) / Double(1 << 53)
        return min + unit * (max - min)
    }
}

// MARK: - Helpers

let gpuCIContext = CIContext(options: [
    .useSoftwareRenderer: false,
    .workingColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!,
    .outputColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!
])

let cpuCIContext = CIContext(options: [
    .useSoftwareRenderer: true,
    .workingColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!,
    .outputColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!
])

func renderCI(_ ciImage: CIImage, from rect: CGRect) -> CGImage? {
    if let cg = gpuCIContext.createCGImage(ciImage, from: rect) {
        return cg
    }
    return cpuCIContext.createCGImage(ciImage, from: rect)
}

func md5Hex(of data: Data) -> String {
    let digest = Insecure.MD5.hash(data: data)
    return digest.map { String(format: "%02x", $0) }.joined()
}

func loadUprightCGImage(at path: String) -> (CGImage, Data)? {
    let url = URL(fileURLWithPath: path)
    guard let data = try? Data(contentsOf: url) else { return nil }
    guard let src = CGImageSourceCreateWithData(data as CFData, nil),
          let rawCG = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return nil
    }
    var orientation: Int32 = 1
    if let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [CFString: Any],
       let orientNum = props[kCGImagePropertyOrientation] as? NSNumber {
        orientation = orientNum.int32Value
    }
    if orientation == 1 {
        return (rawCG, data)
    }
    let ciImage = CIImage(cgImage: rawCG).oriented(forExifOrientation: orientation)
    let extent = ciImage.extent.integral
    let normalized = ciImage.transformed(by: CGAffineTransform(translationX: -extent.origin.x, y: -extent.origin.y))
    let rect = CGRect(x: 0, y: 0, width: extent.width, height: extent.height)
    if let uprightCG = renderCI(normalized, from: rect) {
        return (uprightCG, data)
    }
    return (rawCG, data)
}

func computeDHash64(cgImage: CGImage) -> UInt64 {
    // 9x8 grayscale difference hash
    let w = 9
    let h = 8
    var pixels = [UInt8](repeating: 0, count: w * h)
    let graySpace = CGColorSpaceCreateDeviceGray()
    guard let ctx = CGContext(
        data: &pixels,
        width: w,
        height: h,
        bitsPerComponent: 8,
        bytesPerRow: w,
        space: graySpace,
        bitmapInfo: CGImageAlphaInfo.none.rawValue
    ) else {
        return 0
    }
    ctx.interpolationQuality = .medium
    ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: w, height: h))
    var hash: UInt64 = 0
    var bitIndex: UInt64 = 0
    for row in 0..<h {
        for col in 0..<(w - 1) {
            let left = pixels[row * w + col]
            let right = pixels[row * w + col + 1]
            if left > right {
                hash |= (1 << bitIndex)
            }
            bitIndex += 1
        }
    }
    return hash
}

func dhashHex(_ val: UInt64) -> String {
    return String(format: "%016llx", val)
}

func hammingDistance(_ a: UInt64, _ b: UInt64) -> Int {
    return (a ^ b).nonzeroBitCount
}

// MARK: - Vision OCR & QR Detection

func runScan(path: String) -> ScanOutput {
    guard let (cgImage, rawData) = loadUprightCGImage(at: path) else {
        return ScanOutput(
            ok: false,
            error: "无法读取图片文件: \(path)",
            width: 0,
            height: 0,
            size_bytes: 0,
            md5: "",
            dhash: "",
            detections: []
        )
    }

    let md5 = md5Hex(of: rawData)
    let dh = computeDHash64(cgImage: cgImage)
    var boxes: [OCRTextBox] = []

    let textReq = VNRecognizeTextRequest()
    textReq.recognitionLevel = .accurate
    textReq.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
    textReq.usesLanguageCorrection = true

    let barcodeReq = VNDetectBarcodesRequest()

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    try? handler.perform([textReq, barcodeReq])

    if let textResults = textReq.results {
        for obs in textResults {
            guard let top = obs.topCandidates(1).first else { continue }
            let bb = obs.boundingBox
            // Convert Vision bottom-left normalized coordinates to Web top-left normalized coordinates
            let webX = max(0.0, min(1.0, Double(bb.origin.x)))
            let webY = max(0.0, min(1.0, Double(1.0 - bb.origin.y - bb.size.height)))
            let webW = max(0.0, min(1.0 - webX, Double(bb.size.width)))
            let webH = max(0.0, min(1.0 - webY, Double(bb.size.height)))
            boxes.append(OCRTextBox(
                text: top.string,
                confidence: top.confidence,
                kind: "text",
                x: webX,
                y: webY,
                w: webW,
                h: webH
            ))
        }
    }

    if let barcodeResults = barcodeReq.results {
        for obs in barcodeResults {
            let bb = obs.boundingBox
            let webX = max(0.0, min(1.0, Double(bb.origin.x)))
            let webY = max(0.0, min(1.0, Double(1.0 - bb.origin.y - bb.size.height)))
            let webW = max(0.0, min(1.0 - webX, Double(bb.size.width)))
            let webH = max(0.0, min(1.0 - webY, Double(bb.size.height)))
            let payload = obs.payloadStringValue ?? "二维码/条形码"
            boxes.append(OCRTextBox(
                text: "[二维码] \(payload)",
                confidence: obs.confidence,
                kind: "qrcode",
                x: webX,
                y: webY,
                w: webW,
                h: webH
            ))
        }
    }

    return ScanOutput(
        ok: true,
        error: nil,
        width: cgImage.width,
        height: cgImage.height,
        size_bytes: rawData.count,
        md5: md5,
        dhash: dhashHex(dh),
        detections: boxes
    )
}

// MARK: - Masking & Anti-Fingerprint Rendering

func applyMaskBoxes(
    baseCG: CGImage,
    boxes: [MaskBoxSpec],
    defaultStyle: String,
    defaultLabel: String,
    rng: inout SplitMix64
) -> CGImage {
    guard !boxes.isEmpty else { return baseCG }
    let w = CGFloat(baseCG.width)
    let h = CGFloat(baseCG.height)
    let fullRect = CGRect(x: 0, y: 0, width: w, height: h)

    // Pre-generate heavy blurred & pixelated versions of base image via CoreImage for fast region compositing
    let baseCI = CIImage(cgImage: baseCG)
    let blurRadius = max(14.0, Double(min(w, h)) * 0.024)
    let blurredCI = baseCI
        .clampedToExtent()
        .applyingFilter("CIGaussianBlur", parameters: [kCIInputRadiusKey: blurRadius])
        .cropped(to: fullRect)
    let blurredCG = renderCI(blurredCI, from: fullRect) ?? baseCG

    let pixelScale = max(12.0, Double(min(w, h)) * 0.02)
    let mosaicCI = baseCI
        .clampedToExtent()
        .applyingFilter("CIPixellate", parameters: [kCIInputScaleKey: pixelScale])
        .cropped(to: fullRect)
    let mosaicCG = renderCI(mosaicCI, from: fullRect) ?? baseCG

    let colorSpace = CGColorSpace(name: CGColorSpace.sRGB)!
    guard let ctx = CGContext(
        data: nil,
        width: baseCG.width,
        height: baseCG.height,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else {
        return baseCG
    }

    ctx.draw(baseCG, in: fullRect)

    let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = nsCtx

    for box in boxes {
        let style = (box.style?.isEmpty == false ? box.style! : defaultStyle)
        let label = (box.label?.isEmpty == false ? box.label! : defaultLabel)

        // Expand box slightly with generous padding so OCR characters are 100% covered
        let padX = max(w * 0.008, CGFloat(box.w) * w * 0.08)
        let padY = max(h * 0.006, CGFloat(box.h) * h * 0.18)
        let rawX = CGFloat(box.x) * w - padX
        let rawY = (1.0 - CGFloat(box.y) - CGFloat(box.h)) * h - padY
        let rawW = CGFloat(box.w) * w + padX * 2.0
        let rawH = CGFloat(box.h) * h + padY * 2.0

        let rect = CGRect(
            x: max(0, rawX),
            y: max(0, rawY),
            width: min(w - max(0, rawX), rawW),
            height: min(h - max(0, rawY), rawH)
        )
        guard rect.width > 2, rect.height > 2 else { continue }
        let radius = min(rect.height * 0.45, rect.width * 0.25, 28.0)

        if style == "frosted_blur" {
            // Multi-step feathered frosted capsule so edges melt naturally into photo
            for step in [1.22, 1.10, 1.0] {
                let dw = rect.width * CGFloat(step - 1.0) * 0.5
                let dh = rect.height * CGFloat(step - 1.0) * 0.5
                let stepRect = rect.insetBy(dx: -dw, dy: -dh)
                ctx.saveGState()
                let clipPath = CGPath(
                    roundedRect: stepRect,
                    cornerWidth: min(stepRect.height * 0.48, radius * CGFloat(step)),
                    cornerHeight: min(stepRect.height * 0.48, radius * CGFloat(step)),
                    transform: nil
                )
                ctx.addPath(clipPath)
                ctx.clip()
                ctx.setAlpha(step == 1.0 ? 1.0 : (step == 1.10 ? 0.65 : 0.35))
                ctx.draw(blurredCG, in: fullRect)
                if step == 1.0 {
                    // Subtle milky frosted veil to prevent high-contrast text bleeding through blur
                    ctx.setFillColor(CGColor(srgbRed: 0.98, green: 0.97, blue: 0.96, alpha: 0.26))
                    ctx.fill(stepRect)
                }
                ctx.restoreGState()
            }
        } else if style == "soft_mosaic" {
            ctx.saveGState()
            let clipPath = CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
            ctx.addPath(clipPath)
            ctx.clip()
            ctx.draw(mosaicCG, in: fullRect)
            ctx.restoreGState()
        } else if style == "tape_pill" || style == "emoji_sticker" {
            ctx.saveGState()
            let centerX = rect.midX
            let centerY = rect.midY
            let tiltAngle = CGFloat(rng.nextDouble(min: -0.032, max: 0.032))
            ctx.translateBy(x: centerX, y: centerY)
            ctx.rotate(by: tiltAngle)
            let localRect = CGRect(x: -rect.width / 2, y: -rect.height / 2, width: rect.width, height: rect.height)
            let pillRadius = min(localRect.height * 0.48, 26.0)
            let pillPath = CGPath(roundedRect: localRect, cornerWidth: pillRadius, cornerHeight: pillRadius, transform: nil)

            // Soft aesthetic shadow
            ctx.saveGState()
            ctx.setShadow(offset: CGSize(width: 0, height: -2), blur: 8, color: CGColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.14))
            if style == "tape_pill" {
                ctx.setFillColor(CGColor(srgbRed: 0.985, green: 0.968, blue: 0.942, alpha: 0.96))
            } else {
                ctx.setFillColor(CGColor(srgbRed: 1.0, green: 0.985, blue: 0.988, alpha: 0.95))
            }
            ctx.addPath(pillPath)
            ctx.fillPath()
            ctx.restoreGState()

            // Subtle warm border
            ctx.setStrokeColor(CGColor(srgbRed: 0.91, green: 0.86, blue: 0.82, alpha: 0.7))
            ctx.setLineWidth(max(1.0, min(w, h) * 0.0015))
            ctx.addPath(pillPath)
            ctx.strokePath()

            // Draw aesthetic emoji / short label centered inside pill
            let displayStr: String
            if style == "emoji_sticker" {
                let unitEmoji = label.isEmpty ? "✨" : label
                let repeatCount = max(1, min(6, Int(round(localRect.width / max(18.0, localRect.height * 1.15)))))
                displayStr = Array(repeating: unitEmoji, count: repeatCount).joined(separator: " ")
            } else {
                displayStr = label.isEmpty || label == "✨" ? "✦ 日常碎片 ✦" : label
            }

            let fontSize = max(11.0, min(localRect.height * 0.58, localRect.width * 0.24))
            let font = NSFont.systemFont(ofSize: fontSize, weight: .medium)
            let attrs: [NSAttributedString.Key: Any] = [
                .font: font,
                .foregroundColor: NSColor(srgbRed: 0.42, green: 0.36, blue: 0.33, alpha: 0.88)
            ]
            let attrStr = NSAttributedString(string: displayStr, attributes: attrs)
            let strSize = attrStr.size()
            let drawPt = NSPoint(
                x: -strSize.width / 2.0,
                y: -strSize.height / 2.0
            )
            attrStr.draw(at: drawPt)
            ctx.restoreGState()
        }
    }

    NSGraphicsContext.restoreGraphicsState()
    return ctx.makeImage() ?? baseCG
}

func applyAntiFingerprintAndFilter(
    cgImage: CGImage,
    strength: String,
    filterPreset: String,
    rng: inout SplitMix64
) -> CGImage {
    var ci = CIImage(cgImage: cgImage)
    let origW = Double(cgImage.width)
    let origH = Double(cgImage.height)

    // 1. Color & Aesthetic Tone Preset + Micro Histogram Shift
    var satDelta = 0.0
    var briDelta = 0.0
    var conDelta = 0.0
    let tempNeutral: CGFloat = 6500
    var tempTarget: CGFloat = 6500

    switch filterPreset {
    case "warm_clean":
        satDelta = 0.025
        briDelta = 0.014
        conDelta = 0.018
        tempTarget = 6250 // slightly warmer creamy tone
    case "creamy_film":
        satDelta = -0.03
        briDelta = 0.018
        conDelta = -0.015
        tempTarget = 6180
    case "cool_clear":
        satDelta = 0.015
        briDelta = 0.016
        conDelta = 0.02
        tempTarget = 6780
    default:
        break
    }

    let strengthScale: Double
    switch strength {
    case "none": strengthScale = 0.0
    case "light": strengthScale = 0.65
    case "strong": strengthScale = 1.45
    default: strengthScale = 1.0 // medium
    }

    if strengthScale > 0 || filterPreset != "none" {
        let jSat = 1.0 + satDelta + rng.nextDouble(min: -0.028, max: 0.032) * strengthScale
        let jBri = briDelta + rng.nextDouble(min: -0.012, max: 0.015) * strengthScale
        let jCon = 1.0 + conDelta + rng.nextDouble(min: -0.022, max: 0.026) * strengthScale

        ci = ci.applyingFilter("CIColorControls", parameters: [
            kCIInputSaturationKey: jSat,
            kCIInputBrightnessKey: jBri,
            kCIInputContrastKey: jCon
        ])

        let jitterTemp = tempTarget + CGFloat(rng.nextDouble(min: -140, max: 140) * strengthScale)
        let jitterTint = CGFloat(rng.nextDouble(min: -5.0, max: 5.0) * strengthScale)
        ci = ci.applyingFilter("CITemperatureAndTint", parameters: [
            "inputNeutral": CIVector(x: tempNeutral, y: 0),
            "inputTargetNeutral": CIVector(x: jitterTemp, y: jitterTint)
        ])
    }

    var currentExtent = ci.extent

    // 2. Micro-rotation + Asymmetric Safe Crop + Subtle Corner Luminance Gradient (breaks dHash/pHash/MD5)
    if strengthScale > 0 {
        let angleDeg = rng.nextDouble(min: -0.75, max: 0.75) * strengthScale
        let angleRad = angleDeg * .pi / 180.0
        // Safe zoom factor so rotated rectangle has zero empty corners
        let absSin = abs(sin(angleRad))
        let absCos = abs(cos(angleRad))
        let rotZoom = max(
            (origW * absCos + origH * absSin) / origW,
            (origW * absSin + origH * absCos) / origH
        ) * (1.0 + 0.008 * strengthScale)

        let cx = origW / 2.0
        let cy = origH / 2.0
        var t = CGAffineTransform.identity
        t = t.translatedBy(x: cx, y: cy)
        t = t.rotated(by: angleRad)
        t = t.scaledBy(x: rotZoom, y: rotZoom)
        t = t.translatedBy(x: -cx, y: -cy)
        ci = ci.transformed(by: t)

        // Asymmetric micro-crop (1.2% ~ 3.2% per side) shifts spatial grid cells of perceptual hashes
        let cropL = origW * rng.nextDouble(min: 0.011, max: 0.028) * strengthScale
        let cropR = origW * rng.nextDouble(min: 0.011, max: 0.028) * strengthScale
        let cropB = origH * rng.nextDouble(min: 0.011, max: 0.028) * strengthScale
        let cropT = origH * rng.nextDouble(min: 0.011, max: 0.028) * strengthScale

        let croppedRect = CGRect(
            x: cropL,
            y: cropB,
            width: max(64.0, origW - cropL - cropR),
            height: max(64.0, origH - cropB - cropT)
        ).integral
        ci = ci.cropped(to: croppedRect)
        ci = ci.transformed(by: CGAffineTransform(translationX: -croppedRect.origin.x, y: -croppedRect.origin.y))
        currentExtent = CGRect(x: 0, y: 0, width: croppedRect.width, height: croppedRect.height)

        // Subtle diagonal warm/cool natural light falloff (~2.5% opacity) — visually invisible, shifts low-freq DCT/dHash bits
        let startPt = rng.next() % 2 == 0
            ? CIVector(x: 0, y: currentExtent.height)
            : CIVector(x: currentExtent.width, y: currentExtent.height)
        let endPt = CIVector(x: currentExtent.width - startPt.x, y: 0)
        let grad = CIFilter(name: "CILinearGradient", parameters: [
            "inputPoint0": startPt,
            "inputPoint1": endPt,
            "inputColor0": CIColor(red: 1.0, green: 0.99, blue: 0.97, alpha: 0.032 * min(1.3, strengthScale)),
            "inputColor1": CIColor(red: 0.04, green: 0.03, blue: 0.05, alpha: 0.028 * min(1.3, strengthScale))
        ])?.outputImage?.cropped(to: currentExtent)

        if let g = grad {
            ci = g.composited(over: ci)
        }

        // Imperceptible organic film micro-grain (~1.6% opacity)
        if let noise = CIFilter(name: "CIRandomGenerator")?.outputImage?
            .transformed(by: CGAffineTransform(translationX: CGFloat(rng.next() % 512), y: CGFloat(rng.next() % 512)))
            .cropped(to: currentExtent) {
            let monoNoise = noise.applyingFilter("CIColorMatrix", parameters: [
                "inputRVector": CIVector(x: 0.33, y: 0.33, z: 0.33, w: 0),
                "inputGVector": CIVector(x: 0.33, y: 0.33, z: 0.33, w: 0),
                "inputBVector": CIVector(x: 0.33, y: 0.33, z: 0.33, w: 0),
                "inputAVector": CIVector(x: 0, y: 0, z: 0, w: 0.018 * min(1.4, strengthScale)),
                "inputBiasVector": CIVector(x: 0, y: 0, z: 0, w: 0)
            ])
            ci = monoNoise.composited(over: ci)
        }
    }

    // 3. Cap maximum dimension to 1800px (+ tiny random jitter -6..+0 px) for crisp Xiaohongshu upload & <3MB size
    let maxEdge = max(currentExtent.width, currentExtent.height)
    let targetCap = 1800.0 - Double(rng.next() % 12)
    if maxEdge > targetCap {
        let scale = targetCap / maxEdge
        ci = ci.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        currentExtent = CGRect(
            x: 0,
            y: 0,
            width: floor(currentExtent.width * scale),
            height: floor(currentExtent.height * scale)
        )
    }

    return renderCI(ci, from: currentExtent) ?? cgImage
}

func encodeCleanJPEG(cgImage: CGImage, maxBytes: Int) -> Data? {
    var quality: CGFloat = 0.91
    while quality >= 0.45 {
        let mutableData = CFDataCreateMutable(nil, 0)!
        guard let dest = CGImageDestinationCreateWithData(
            mutableData,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        // Intentionally omit original EXIF/GPS/Software dictionaries so metadata is 100% clean
        let props: [CFString: Any] = [
            kCGImageDestinationLossyCompressionQuality: quality
        ]
        CGImageDestinationAddImage(dest, cgImage, props as CFDictionary)
        if CGImageDestinationFinalize(dest) {
            let data = mutableData as Data
            if data.count <= maxBytes || quality <= 0.50 {
                return data
            }
        }
        quality -= 0.07
    }
    return nil
}

func runProcess(configPath: String) -> ProcessOutput {
    guard let cfgData = try? Data(contentsOf: URL(fileURLWithPath: configPath)),
          let spec = try? JSONDecoder().decode(ProcessInput.self, from: cfgData) else {
        return ProcessOutput(
            ok: false,
            error: "无法解析处理配置 JSON: \(configPath)",
            width: 0,
            height: 0,
            size_bytes: 0,
            before_md5: "",
            after_md5: "",
            before_dhash: "",
            after_dhash: "",
            hamming_distance: 0
        )
    }

    guard let (origCG, origData) = loadUprightCGImage(at: spec.input_path) else {
        return ProcessOutput(
            ok: false,
            error: "无法读取输入图片: \(spec.input_path)",
            width: 0,
            height: 0,
            size_bytes: 0,
            before_md5: "",
            after_md5: "",
            before_dhash: "",
            after_dhash: "",
            hamming_distance: 0
        )
    }

    let beforeMD5 = md5Hex(of: origData)
    let beforeDHash = computeDHash64(cgImage: origCG)

    let seedVal = spec.seed ?? UInt64(Date().timeIntervalSince1970 * 1000)
    var rng = SplitMix64(seed: seedVal)

    let maskedCG = applyMaskBoxes(
        baseCG: origCG,
        boxes: spec.boxes ?? [],
        defaultStyle: spec.mask_style ?? "frosted_blur",
        defaultLabel: spec.sticker_text ?? "✨",
        rng: &rng
    )

    let processedCG = applyAntiFingerprintAndFilter(
        cgImage: maskedCG,
        strength: spec.anti_dup_strength ?? "medium",
        filterPreset: spec.filter_preset ?? "warm_clean",
        rng: &rng
    )

    let maxBytes = spec.max_bytes ?? 2_950_000
    guard let outData = encodeCleanJPEG(cgImage: processedCG, maxBytes: maxBytes) else {
        return ProcessOutput(
            ok: false,
            error: "图片编码失败",
            width: 0,
            height: 0,
            size_bytes: 0,
            before_md5: beforeMD5,
            after_md5: "",
            before_dhash: dhashHex(beforeDHash),
            after_dhash: "",
            hamming_distance: 0
        )
    }

    let outURL = URL(fileURLWithPath: spec.output_path)
    try? FileManager.default.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    do {
        try outData.write(to: outURL)
    } catch {
        return ProcessOutput(
            ok: false,
            error: "写入输出图片失败: \(error.localizedDescription)",
            width: 0,
            height: 0,
            size_bytes: 0,
            before_md5: beforeMD5,
            after_md5: "",
            before_dhash: dhashHex(beforeDHash),
            after_dhash: "",
            hamming_distance: 0
        )
    }

    let afterMD5 = md5Hex(of: outData)
    let afterDHash = computeDHash64(cgImage: processedCG)
    let dist = hammingDistance(beforeDHash, afterDHash)

    return ProcessOutput(
        ok: true,
        error: nil,
        width: processedCG.width,
        height: processedCG.height,
        size_bytes: outData.count,
        before_md5: beforeMD5,
        after_md5: afterMD5,
        before_dhash: dhashHex(beforeDHash),
        after_dhash: dhashHex(afterDHash),
        hamming_distance: dist
    )
}

// MARK: - CLI Entrypoint

let args = CommandLine.arguments
let encoder = JSONEncoder()

if args.count >= 3 && args[1] == "scan" {
    let res = runScan(path: args[2])
    if let json = try? encoder.encode(res), let s = String(data: json, encoding: .utf8) {
        print(s)
    }
} else if args.count >= 3 && args[1] == "process" {
    let res = runProcess(configPath: args[2])
    if let json = try? encoder.encode(res), let s = String(data: json, encoding: .utf8) {
        print(s)
    }
} else {
    let usage = ["ok": false, "error": "Usage: vision_engine <scan image_path | process config_json>"] as [String: Any]
    if let d = try? JSONSerialization.data(withJSONObject: usage), let s = String(data: d, encoding: .utf8) {
        print(s)
    }
    exit(1)
}
