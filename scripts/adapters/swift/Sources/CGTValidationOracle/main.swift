import CGTCalcCore
import Darwin
import Foundation

private struct Request: Decodable {
    let input: String
}

private struct OracleIdentity: Encodable {
    let name = "cgtcalc"
    let version = "29adf5bf39f870d4098bc828f356864190e41969"
}

private struct Capabilities: Encodable {
    let compared = ["disposals", "matches", "holdings"]
    let unavailable = [
        "income": "CGTCalcCore does not independently report cash dividend income or withholding tax."
    ]
}

private struct Match: Encodable {
    let rule: String
    let quantity: String
    let acquisition_date: String?
}

private struct DisposalRecord: Encodable {
    let date: String
    let ticker: String
    let period: String
    let quantity: String
    let gross_proceeds: String
    let proceeds: String
    let allowable_cost: String
    let gain_or_loss: String
    let matches: [Match]
}

private struct Holding: Encodable {
    let ticker: String
    let quantity: String
    let total_cost: String
}

private struct Income: Encodable {
    let period: String
    let dividend_income: String
    let dividend_tax_paid: String
}

private struct Success: Encodable {
    let schema_version = 1
    let oracle = OracleIdentity()
    let disposals: [DisposalRecord]
    let holdings: [Holding]
    let income: [Income] = []
    let capabilities = Capabilities()
}

private struct ErrorDetail: Encodable {
    let code: String
    let message: String
}

private struct Failure: Encodable {
    let schema_version = 1
    let oracle = OracleIdentity()
    let error: ErrorDetail
}

private struct MatchKey: Hashable {
    let rule: String
    let acquisitionDate: String
}

private func decimalString(_ value: Decimal) -> String {
    NSDecimalNumber(decimal: value).stringValue
}

private func dateFormatter() -> DateFormatter {
    let formatter = DateFormatter()
    formatter.calendar = Calendar(identifier: .gregorian)
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(secondsFromGMT: 0)
    formatter.dateFormat = "yyyy-MM-dd"
    return formatter
}

private func translatedMatches(_ disposal: Disposal, formatter: DateFormatter) -> [Match] {
    let saleDate = formatter.string(from: disposal.sellTransaction.date)
    var quantities: [MatchKey: Decimal] = [:]
    for match in disposal.bedAndBreakfastMatches {
        let acquisitionDate = formatter.string(from: match.buyTransaction.date)
        let key = MatchKey(
            rule: acquisitionDate == saleDate ? "SameDay" : "BedAndBreakfast",
            acquisitionDate: acquisitionDate)
        quantities[key, default: 0] += match.quantity
    }
    // Section 104 provenance entries describe a single undated pool attribution.
    let poolQuantity = disposal.section104Matches.reduce(Decimal(0)) { $0 + $1.quantity }
    if poolQuantity != 0 {
        quantities[MatchKey(rule: "Section104", acquisitionDate: "")] = poolQuantity
    }
    return quantities.keys.sorted {
        if $0.rule != $1.rule { return $0.rule < $1.rule }
        return $0.acquisitionDate < $1.acquisitionDate
    }.map { key in
        Match(
            rule: key.rule,
            quantity: decimalString(quantities[key, default: 0]),
            acquisition_date: key.acquisitionDate.isEmpty ? nil : key.acquisitionDate)
    }
}

private func translatedResult(_ result: CalculationResult) -> Success {
    let formatter = dateFormatter()
    // CalculationSession uses SameDayDisposalMerger before matching: each asset/day
    // is already one effective disposal, with exact total proceeds and expenses.
    let disposals = result.taxYearSummaries.flatMap(\.disposals).sorted {
        if $0.sellTransaction.date != $1.sellTransaction.date {
            return $0.sellTransaction.date < $1.sellTransaction.date
        }
        return $0.sellTransaction.asset < $1.sellTransaction.asset
    }.map { disposal in
        let sale = disposal.sellTransaction
        let startYear = disposal.taxYear.startYear
        let endYear = String(format: "%02d", (startYear + 1) % 100)
        return DisposalRecord(
            date: formatter.string(from: sale.date),
            ticker: sale.asset,
            period: "\(startYear)/\(endYear)",
            quantity: decimalString(sale.quantity),
            gross_proceeds: decimalString(disposal.rawProceeds),
            proceeds: decimalString(disposal.rawProceeds - sale.expenses),
            // Upstream includes outbound expenses in rawAllowableCosts. Our wire
            // cost is acquisition-only; net proceeds already deduct those fees.
            allowable_cost: decimalString(disposal.rawAllowableCosts - sale.expenses),
            gain_or_loss: decimalString(disposal.rawGain),
            matches: translatedMatches(disposal, formatter: formatter))
    }
    let holdings = result.holdings.keys.sorted().compactMap { ticker -> Holding? in
        guard let holding = result.holdings[ticker] else { return nil }
        return Holding(
            ticker: ticker,
            quantity: decimalString(holding.quantity),
            total_cost: decimalString(holding.costBasis))
    }
    return Success(disposals: disposals, holdings: holdings)
}

private func emit(_ response: some Encodable) -> Int32 {
    do {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        var data = try encoder.encode(response)
        data.append(0x0A)
        try FileHandle.standardOutput.write(contentsOf: data)
        return 0
    } catch {
        let message = "Swift oracle output failure: \(String(reflecting: error))\n"
        FileHandle.standardError.write(Data(message.utf8))
        return 1
    }
}

private func failure(_ code: String, _ error: any Error) -> Int32 {
    // Keep both the upstream enum case/type and its human-readable explanation.
    emit(Failure(error: ErrorDetail(
        code: code,
        message: "\(String(reflecting: error)): \(error.localizedDescription)")))
}

private func run() -> Int32 {
    let arguments = Array(CommandLine.arguments.dropFirst())
    if arguments == ["--identity"] {
        return emit(Success(disposals: [], holdings: []))
    }
    guard arguments.isEmpty else {
        return emit(Failure(error: ErrorDetail(
            code: "schema_error", message: "Expected no arguments or --identity.")))
    }

    let request: Request
    do {
        let data = try FileHandle.standardInput.readToEnd() ?? Data()
        request = try JSONDecoder().decode(Request.self, from: data)
    } catch let error as DecodingError {
        return failure("schema_error", error)
    } catch {
        let status = failure("io_error", error)
        return status == 0 ? 1 : status
    }

    do {
        let input = try InputParser.parse(content: request.input)
        let result = try CGTEngine.calculate(inputData: input)
        return emit(translatedResult(result))
    } catch let error as ParserError {
        return failure("schema_error", error)
    } catch let error as CalculationInputError {
        return failure("oracle_rejected", error)
    } catch let error as CalculationError {
        return failure("oracle_rejected", error)
    } catch let error as TaxRateProviderError {
        return failure("oracle_rejected", error)
    } catch let error as TaxRateLookup.LookupError {
        return failure("oracle_rejected", error)
    } catch {
        // Unexpected library/bridge failures are harness errors, never an
        // applicability skip or an upstream semantic rejection.
        let status = failure("internal_error", error)
        return status == 0 ? 1 : status
    }
}

exit(run())
