// 画 app 图标：和控制台的 web/icon.svg 同一个图形（深色圆角方块里一个带转发箭头的对话气泡），
// 按 macOS 图标网格留边，输出 iconutil 要的各个尺寸。用法：make-icon <目录.iconset>
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

func draw(_ px: Int) -> CGImage {
    let ctx = CGContext(data: nil, width: px, height: px, bitsPerComponent: 8, bytesPerRow: 0,
                        space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    // 换成和 SVG 一样 y 朝下的坐标，1024 见方
    ctx.translateBy(x: 0, y: CGFloat(px))
    ctx.scaleBy(x: CGFloat(px) / 1024, y: -CGFloat(px) / 1024)
    ctx.addPath(CGPath(roundedRect: CGRect(x: 100, y: 100, width: 824, height: 824), cornerWidth: 185, cornerHeight: 185, transform: nil))
    ctx.setFillColor(CGColor(srgbRed: 0.067, green: 0.067, blue: 0.067, alpha: 1))
    ctx.fillPath()
    // 下面用 SVG 的 32 单位坐标
    ctx.translateBy(x: 100, y: 100)
    ctx.scaleBy(x: 824 / 32, y: 824 / 32)
    let bubble = CGMutablePath()
    bubble.move(to: CGPoint(x: 9, y: 10.5))
    bubble.addArc(tangent1End: CGPoint(x: 25, y: 10.5), tangent2End: CGPoint(x: 25, y: 21.5), radius: 2)
    bubble.addArc(tangent1End: CGPoint(x: 25, y: 21.5), tangent2End: CGPoint(x: 16, y: 21.5), radius: 2)
    bubble.addLine(to: CGPoint(x: 16, y: 21.5))
    bubble.addLine(to: CGPoint(x: 12, y: 25))
    bubble.addLine(to: CGPoint(x: 12, y: 21.5))
    bubble.addArc(tangent1End: CGPoint(x: 7, y: 21.5), tangent2End: CGPoint(x: 7, y: 10.5), radius: 2)
    bubble.addArc(tangent1End: CGPoint(x: 7, y: 10.5), tangent2End: CGPoint(x: 25, y: 10.5), radius: 2)
    bubble.closeSubpath()
    let arrow = CGMutablePath()
    arrow.move(to: CGPoint(x: 13, y: 16))
    arrow.addLine(to: CGPoint(x: 19, y: 16))
    arrow.move(to: CGPoint(x: 16.5, y: 13.5))
    arrow.addLine(to: CGPoint(x: 19, y: 16))
    arrow.addLine(to: CGPoint(x: 16.5, y: 18.5))
    ctx.setStrokeColor(CGColor(srgbRed: 1, green: 1, blue: 1, alpha: 1))
    ctx.setLineWidth(1.8)
    ctx.setLineJoin(.round)
    ctx.setLineCap(.round)
    ctx.addPath(bubble)
    ctx.addPath(arrow)
    ctx.strokePath()
    return ctx.makeImage()!
}

let dir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let name = "icon_\(size)x\(size)" + (scale == 2 ? "@2x" : "") + ".png"
        let dest = CGImageDestinationCreateWithURL(dir.appendingPathComponent(name) as CFURL, UTType.png.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(dest, draw(size * scale), nil)
        guard CGImageDestinationFinalize(dest) else { fatalError("写不了 \(name)") }
    }
}
