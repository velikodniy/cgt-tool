// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "CGTValidationOracle",
    platforms: [.macOS(.v15)],
    products: [
        .executable(name: "cgt-validation-oracle", targets: ["CGTValidationOracle"])
    ],
    dependencies: [
        .package(
            url: "https://github.com/mattjgalloway/cgtcalc",
            revision: "29adf5bf39f870d4098bc828f356864190e41969")
    ],
    targets: [
        .executableTarget(
            name: "CGTValidationOracle",
            dependencies: [.product(name: "CGTCalcCore", package: "cgtcalc")])
    ]
)
