// swift-tools-version: 5.9
import PackageDescription

let strictConcurrency: [SwiftSetting] = [
    .enableUpcomingFeature("StrictConcurrency"),
]

let package = Package(
    name: "QBNASMacAgent",
    platforms: [
        .macOS(.v13),
    ],
    products: [
        .library(name: "QBNASCore", targets: ["QBNASCore"]),
        .executable(name: "QBNASAgent", targets: ["QBNASAgent"]),
        .executable(name: "QBNASSelftest", targets: ["QBNASSelftest"]),
    ],
    dependencies: [
        .package(url: "https://github.com/groue/GRDB.swift.git", from: "6.29.3"),
        .package(url: "https://github.com/apple/swift-argument-parser.git", from: "1.5.0"),
    ],
    targets: [
        .target(
            name: "QBNASCore",
            dependencies: [
                .product(name: "GRDB", package: "GRDB.swift"),
            ],
            path: "Sources/Core",
            swiftSettings: strictConcurrency
        ),
        .executableTarget(
            name: "QBNASAgent",
            dependencies: [
                "QBNASCore",
                .product(name: "ArgumentParser", package: "swift-argument-parser"),
            ],
            path: "Sources/App",
            swiftSettings: strictConcurrency
        ),
        .executableTarget(
            name: "QBNASSelftest",
            dependencies: ["QBNASCore"],
            path: "Sources/Tests",
            swiftSettings: strictConcurrency
        ),
    ]
)
