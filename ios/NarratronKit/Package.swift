// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "NarratronKit",
    platforms: [
        .iOS(.v17),
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "NarratronKit",
            targets: ["NarratronKit"]
        ),
    ],
    targets: [
        .target(
            name: "NarratronKit",
            path: "Sources/NarratronKit"
        ),
        .testTarget(
            name: "NarratronKitTests",
            dependencies: ["NarratronKit"],
            path: "Tests/NarratronKitTests"
        ),
    ]
)
