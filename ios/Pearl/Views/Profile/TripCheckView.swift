import SwiftUI

// Profile › Trip check (product owner, 2026-11-29): "Why no trip?", for the
// owner only, a plain admin page like AU-01 AI usage. The server answers 404
// to anyone else (PEARL_OWNER_EMAILS), and Profile shows the row only when
// /api/profile says `trip_check`. Two date fields (the last 7 days by
// default) on the Pearl date sheet, Check, then the reason in plain words
// and each row with where Pearl placed it and from what. The raw text is
// monospaced and small, to screenshot.

/// GET /api/trips/check.
struct TripCheck: Decodable {
    struct Home: Decodable {
        let city: String
        let currency: String
    }

    struct Row: Decodable, Identifiable {
        let id: String
        let date: String
        let amount: Double
        let merchant: String
        let originalDescription: String
        let name: String
        let currency: String
        let city: String
        let region: String
        let country: String
        let channel: String
        let inPerson: Bool
        let place: String
        let source: String

        enum CodingKeys: String, CodingKey {
            case id, date, amount, merchant, name, currency, city, region, country, channel, place, source
            case originalDescription = "original_description"
            case inPerson = "in_person"
        }
    }

    let lines: [String]
    let home: Home
    let total: Int
    let rows: [Row]
}

@MainActor
struct TripCheckView: View {
    @EnvironmentObject private var app: AppModel
    @State private var start = Calendar.current.date(byAdding: .day, value: -6, to: Date()) ?? Date()
    @State private var end = Date()
    @State private var picking: Field?
    @State private var check: TripCheck?
    @State private var busy = false
    @State private var error: String?

    /// The date sheet takes the field it is for (sheet-item-not-flag).
    enum Field: String, Identifiable {
        case start, end
        var id: String { rawValue }
    }

    var body: some View {
        ProfilePage {
            VStack(alignment: .leading, spacing: 12) {
                PageTitle(title: "Trip check", line: "Why Pearl found no trip. Only you see this.")
                HStack(spacing: 12) {
                    dateField("From", start, .start)
                    dateField("To", end, .end)
                }
                Button(busy ? "Checking…" : "Check") { Task { await load() } }
                    .buttonStyle(APPrimaryButtonStyle())
                    .disabled(busy)
                    .accessibilityIdentifier("trip-check-go")
                if let error = error {
                    APErrorLine(text: error)
                }
                if let c = check {
                    results(c)
                }
            }
        }
        .sheet(item: $picking) { field in
            PearlDateSheet(title: field == .start ? "From" : "To",
                           selection: field == .start ? $start : $end, range: .pastOnly)
        }
    }

    /// A field well showing the date; tapping it opens the Pearl date sheet.
    private func dateField(_ label: String, _ day: Date, _ field: Field) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(label).font(Nacre.footnote).foregroundColor(Pearl.muted).padding(.horizontal, 4)
            Button { picking = field } label: {
                HStack {
                    Text(Self.dayLabel(day)).font(Nacre.body).foregroundColor(Pearl.ink)
                    Spacer(minLength: 4)
                    Image(systemName: "calendar").font(.system(size: 15)).foregroundColor(Pearl.muted)
                        .accessibilityHidden(true)
                }
                .padding(.horizontal, 14)
                .frame(minHeight: 44)
                .wellStyle(focused: picking == field)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(label), \(Self.dayLabel(day))")
            .accessibilityIdentifier("trip-check-\(field.rawValue)")
        }
        .frame(maxWidth: .infinity)
    }

    @ViewBuilder
    private func results(_ c: TripCheck) -> some View {
        APCard {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(c.lines, id: \.self) { line in
                    Text(line).font(Nacre.body).foregroundColor(Pearl.ink)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Text("Home: \(c.home.city.isEmpty ? "not known" : c.home.city) · \(c.home.currency.isEmpty ? "no currency" : c.home.currency)")
                    .font(Nacre.footnote).foregroundColor(Pearl.muted)
            }
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("trip-check-reason")
        }
        CardCaption(c.total > c.rows.count ? "\(c.rows.count) of \(c.total) rows" : "\(c.rows.count) rows")
        if !c.rows.isEmpty {
            APCard {
                ForEach(Array(c.rows.enumerated()), id: \.element.id) { i, row in
                    if i > 0 { APSeparator(afterFace: false) }
                    rowView(row)
                }
            }
        }
    }

    private func rowView(_ r: TripCheck.Row) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline) {
                Text(r.merchant).font(Nacre.headline).foregroundColor(Pearl.ink)
                Spacer(minLength: 8)
                Text(String(format: "%.2f", r.amount) + (r.currency.isEmpty ? "" : " \(r.currency)"))
                    .font(Nacre.body).foregroundColor(Pearl.moneyOut).monospacedDigit()
            }
            Text("\(r.date) · \(r.place.isEmpty ? "No place" : r.place) · \(Self.sourceName(r.source))")
                .font(Nacre.footnote).foregroundColor(r.place.isEmpty ? Pearl.muted : Pearl.action)
            Text(Self.raw(r))
                .font(.system(size: 11, design: .monospaced)).foregroundColor(Pearl.muted)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        .padding(.horizontal, 16).padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    static func sourceName(_ s: String) -> String {
        switch s {
        case "plaid": return "from Plaid"
        case "descriptor": return "from the descriptor"
        case "currency": return "from the currency"
        case "foreign_amount": return "from a foreign amount"
        default: return "no source"
        }
    }

    /// The raw fields, one per line, to screenshot.
    static func raw(_ r: TripCheck.Row) -> String {
        let loc = [r.city, r.region, r.country].filter { !$0.isEmpty }.joined(separator: ", ")
        return ["orig: \(r.originalDescription.isEmpty ? "-" : r.originalDescription)",
                "name: \(r.name.isEmpty ? "-" : r.name)",
                "plaid: \(loc.isEmpty ? "-" : loc) · \(r.channel.isEmpty ? "-" : r.channel) · \(r.inPerson ? "in person" : "online")"]
            .joined(separator: "\n")
    }

    static func dayLabel(_ d: Date) -> String {
        let f = DateFormatter()
        f.dateFormat = "MMM d, yyyy"
        return f.string(from: d)
    }

    static func iso(_ d: Date) -> String {
        let f = DateFormatter()
        f.calendar = Calendar(identifier: .gregorian)
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f.string(from: d)
    }

    private func load() async {
        guard start <= end else {
            error = "Pick a start date on or before the end date."
            return
        }
        busy = true
        defer { busy = false }
        do {
            check = try await app.api.get("api/trips/check", query: ["start": Self.iso(start), "end": Self.iso(end)])
            error = nil
        } catch {
            self.error = app.handle(error)
        }
    }
}
